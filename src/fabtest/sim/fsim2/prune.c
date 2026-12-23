/* Static classes of (fault, config) pairs for fault-simulation pruning (fabtest sim/fsim2).
 *
 * Inputs: the generic netlist (fastsim arrays), the cells in rank order, the per-net start
 * values (-1 unknown, 0 / 1: a netlist constant or a configuration latch holding after the
 * load), a per-net mask of the configuration path (fan-in of latch E / D and flop clocks),
 * the driver cell of every net, the sampled output nets and the faults.
 *
 * 1. Constants are propagated through AND / OR / NOT / BUF (passes in rank order until no
 *    net changes); latches and flops never become constant here.
 * 2. Pad reach: backward from the non-constant sampled outputs over non-constant nets
 *    (combinational inputs, flop D and E: the vectors clock them).
 * 3. Class per fault: 1 K (configuration path, or fan-in of a closed loop of gates that
 *    reaches a pad, when loops is set), 2 C (stuck opposite to a constant),
 *    3 V (reaches a pad) - simulated; 0 N (stuck at its constant) or U (no pad reach) -
 *    the fault-free lane's status.
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

enum { AND = 0, OR = 1, NOT = 2, BUF = 3, LATCH = 4, DFF = 5 };

/* loop[n] = 1 for the nets on a cycle of non-constant gates (Tarjan's strongly connected
 * components over the gates' inputs, without recursion). -1: no memory. */
static int find_loops(int n_nets, int n_cells, const int *type, const int *a, const int *b,
                      const int *out, const int *driver, const signed char *val, unsigned char *loop)
{
    int *num = calloc((size_t)n_nets * 4, sizeof(int));   /* order of visit (0: none), lowest reached, two stacks */
    unsigned char *state = calloc((size_t)n_nets, 1);     /* next input; 8: on the component stack */
    if (!num || !state) { free(num); free(state); return -1; }
    int *low = num + n_nets, *path = low + n_nets, *comp = path + n_nets, count = 0;
    for (int r = 0; r < n_cells; r++) {
        if (type[r] == LATCH || type[r] == DFF || val[out[r]] >= 0 || num[out[r]]) continue;
        int np = 0, nc = 0;
        path[np++] = comp[nc++] = out[r];
        num[out[r]] = low[out[r]] = ++count;
        state[out[r]] = 8;
        while (np) {
            int n = path[np - 1], i = driver[n], q = state[n] & 3, two = type[i] == AND || type[i] == OR;
            if (q <= two) {
                int p = q ? b[i] : a[i], d = driver[p];
                state[n]++;
                if (p == n) loop[n] = 1;
                if (d < 0 || type[d] == LATCH || type[d] == DFF || val[p] >= 0) continue;
                if (!num[p]) {
                    num[p] = low[p] = ++count;
                    state[p] = 8;
                    path[np++] = comp[nc++] = p;
                } else if ((state[p] & 8) && num[p] < low[n]) low[n] = num[p];
                continue;
            }
            np--;
            if (np && low[n] < low[path[np - 1]]) low[path[np - 1]] = low[n];
            if (low[n] == num[n]) {   /* n's component is on top of comp */
                int many = comp[nc - 1] != n, m;
                do {
                    m = comp[--nc];
                    state[m] &= 3;
                    if (many) loop[m] = 1;
                } while (m != n);
            }
        }
    }
    free(num); free(state);
    return 0;
}

int prune_classify(int n_nets, int n_cells, const int *type, const int *a, const int *b,
                   const int *c, const int *out, const int *order, signed char *val,
                   const unsigned char *kmask, const int *driver, int loops, int n_out, const int *out_nets,
                   int n_faults, const int *fnet, const int *fpol, unsigned char *cls)
{
    for (int pass = 0; pass < 256; pass++) {
        int changed = 0;
        for (int j = 0; j < n_cells; j++) {
            int i = order[j], o = out[i], t = type[i];
            if (val[o] >= 0 || t == LATCH || t == DFF) continue;
            int va = val[a[i]], vb = (t == AND || t == OR) ? val[b[i]] : -1, v = -1;
            if (t == AND) v = (va == 0 || vb == 0) ? 0 : (va == 1 && vb == 1) ? 1 : -1;
            else if (t == OR) v = (va == 1 || vb == 1) ? 1 : (va == 0 && vb == 0) ? 0 : -1;
            else if (t == NOT) v = va < 0 ? -1 : 1 - va;
            else v = va;
            if (v >= 0) { val[o] = (signed char)v; changed = 1; }
        }
        if (!changed) break;
        if (pass == 255) return -1;
    }
    unsigned char *reach = calloc((size_t)n_nets, 1), *loop = calloc((size_t)n_nets, 1);
    int *stack = malloc((size_t)n_nets * sizeof(int));
    if (!reach || !loop || !stack) { free(reach); free(loop); free(stack); return -2; }
    int sp = 0;
    for (int k = 0; k < n_out; k++) {
        int o = out_nets[k];
        if (val[o] < 0 && !reach[o]) { reach[o] = 1; stack[sp++] = o; }
    }
    while (sp) {
        int x = stack[--sp], i = driver[x];
        if (i < 0) continue;
        int ins[3], ni = 0, t = type[i];
        if (t == AND || t == OR) { ins[0] = a[i]; ins[1] = b[i]; ni = 2; }
        else if (t == NOT || t == BUF) { ins[0] = a[i]; ni = 1; }
        else if (t == DFF) { ins[0] = b[i]; ins[1] = c[i]; ins[2] = a[i]; ni = 3; }   /* E, D, clock (a flop may drive it) */
        else if (t == LATCH) { ins[0] = a[i]; ins[1] = b[i]; ni = 2; } /* not holding: E, D */
        for (int q = 0; q < ni; q++) {
            int p = ins[q];
            if (p >= 0 && p < n_nets && val[p] < 0 && !reach[p]) { reach[p] = 1; stack[sp++] = p; }
        }
    }
    if (loops && find_loops(n_nets, n_cells, type, a, b, out, driver, val, loop)) {
        free(reach); free(loop); free(stack);
        return -2;
    }
    /* A closed loop of non-constant gates keeps what the load left in it: when it reaches a pad, its
     * fan-in counts as configuration path. */
    for (int n = 0; n < n_nets; n++) {
        loop[n] = loop[n] && reach[n];
        if (loop[n]) stack[sp++] = n;
    }
    while (sp) {
        int i = driver[stack[--sp]];
        if (i < 0 || type[i] == LATCH || type[i] == DFF) continue;
        int two = type[i] == AND || type[i] == OR;
        for (int q = 0; q <= two; q++) {
            int p = q ? b[i] : a[i];
            if (!loop[p]) { loop[p] = 1; stack[sp++] = p; }
        }
    }
    for (int k = 0; k < n_faults; k++) {
        int n = fnet[k];
        if (kmask[n] || loop[n]) cls[k] = 1;
        else if (val[n] >= 0 && val[n] != fpol[k]) cls[k] = 2;
        else if (val[n] >= 0) cls[k] = 0;
        else if (!reach[n]) cls[k] = 0;
        else cls[k] = 3;
    }
    free(reach); free(loop); free(stack);
    return 0;
}
