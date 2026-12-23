/* Bit-parallel, 3-valued, event-driven fault simulator (one fault per lane).
 *
 * Every net holds two bitmasks per 64-lane word: H (value may be 1) and
 * L (value may be 0): 0 = (H 0, L 1), 1 = (1, 0), X = (1, 1). Lane 0 of
 * word 0 is the fault-free machine; every other lane carries one stuck-at
 * fault, applied as a mask whenever its net gets a new value (a Verilog
 * force that is never released).
 *
 * Cells: AND, OR, NOT, BUF (Verilog 3-valued semantics), the X-pessimistic
 * $_DLATCH_P_ and $_DFFE_PP_ models of sim/seq_models.v. Evaluation is
 * event driven: a cell is re-evaluated when one of its input nets changes,
 * in order of a topological rank of the cell graph (strongly connected
 * components, i.e. structural loops through the switch matrix, iterate to
 * their fixed point). Lanes that do not settle (a loop that oscillates under
 * the fault) are reported as timeouts and set to X.
 *
 * Flops update as Verilog non-blocking assignments: a flop's new value is
 * held back until no event is left, then every flop takes its new value at
 * once, so a flop never samples another flop's value from the same edge. A
 * flop whose clock is X may see an edge at any of its evaluations (an X clock
 * can toggle unseen): it keeps Q where Q = D and goes X elsewhere.
 *
 * Time line as in the testbenches: inputs 0 and settle (t = 0); faults
 * applied and settle (t = 1 ns); then per step: apply inputs, settle,
 * compare the sampled outputs with lane 0.
 *
 * Transition faults (edge, see fsim_run): a lane's fault is not a constant but a change that comes
 * one clock late. raw is what the net's driver gives in that lane, old is raw at the last clock
 * edge. In an at-speed window slow-to-rise is raw AND old, slow-to-fall raw OR old; in a slow
 * window the net has its raw value. A storage cell on a faulty net keeps raw, not the late value.
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

enum { C_AND = 0, C_OR = 1, C_NOT = 2, C_BUF = 3, C_LATCH = 4, C_DFF = 5 };
enum { MAXW = 16 };
enum { SWEEPS = 200 };   /* sweep_random */

typedef uint64_t u64;

/* What one evaluation reads and writes sits together: an evaluation is a handful of cache
 * misses, and they are most of its cost on a netlist of a million nets. */
typedef struct {
    int type, a, b, c, out, rank;                /* LATCH: a=E b=D; DFF: a=C b=E c=D */
    int rd0, rd1;                                /* the output net's readers in rd_idx */
    int fslot;                                   /* the output net's fault mask slot or -1 */
    int inq, bnext;                              /* event queue: queued, next cell of the rank */
    int pad;
} Cell;

typedef struct {
    int n_nets, n_cells, W;
    Cell *cell;
    const int *rd_off, *rd_idx;                  /* readers of a net (cells) */
    const int *dff_slot;                         /* cell -> dff index or -1 */
    u64 *V;                                      /* n_nets * 2 W: H words, then L words */
    u64 *CQH, *CQL;                              /* n_dff * W : previous clock value */
    u64 *PH, *PL;                                /* n_dff * W : new value not yet applied */
    char *ispend;                                /* n_dff : a new value is held back */
    int *pend, npend;                            /* cells with a held-back value */
    int *fidx;                                   /* net -> fault mask slot or -1 */
    u64 *M0, *M1;                                /* slot * W */
    /* event queue (rank buckets) */
    int hn, *bhead, minr, nr;
    u64 *bmap;
    u64 *dead;                                   /* lanes given up (oscillation): kept X */
    /* power-up enumeration: written tracking (after the deposits, as the testbench) */
    const int *st_slot;                          /* cell -> storage slot or -1 (NULL: off) */
    u64 *wr;                                     /* n_store * W: lanes definitely written */
    u64 *pw;                                     /* n_store * W: lanes possibly written (or NULL) */
    int track, nomem;
    /* local oscillation model: only the nets that keep changing go X */
    int osc_local;
    u64 *oscx;                                   /* n_nets * W: lanes held at X (sticky) */
    u64 *netchg;                                 /* n_nets * W: lanes changed in the check round */
    int *touched, ntouched, rec;                 /* nets with netchg bits, recording on */
    u64 *osc;                                    /* W: lanes that oscillated (reported as T) */
    /* transition faults: slot * 2 W (H words, then L words) */
    u64 *raw, *old;                              /* raw NULL: stuck-at faults */
    int late, edge;                              /* an at-speed window; the edge not yet passed on */
    int nslot; const int *slot_net;
    int fair, *fbuf;                             /* sweeps in random order before a lane is given up */
    u64 rng;
} Sim;

#define VH(s, n) ((s)->V + (size_t)(n) * 2 * (s)->W)
#define VL(s, n) (VH(s, n) + (s)->W)

/* Event queue: one bucket per topological rank, a bitmap of non-empty
 * buckets, and the lowest possibly non-empty rank. Push and pop are O(1)
 * apart from a word scan of the bitmap. Cells of one rank are popped LIFO. */
static inline void hpush(Sim *s, int cell) {
    Cell *c = s->cell + cell;
    if (c->inq) return;
    c->inq = 1;
    int r = c->rank;
    c->bnext = s->bhead[r];
    s->bhead[r] = cell;
    s->bmap[r >> 6] |= (u64)1 << (r & 63);
    if (r < s->minr) s->minr = r;
    s->hn++;
}

static inline int hpop(Sim *s) {   /* caller ensures hn > 0 */
    int w = s->minr >> 6;
    u64 x = s->bmap[w] & (~(u64)0 << (s->minr & 63));
    while (!x) x = s->bmap[++w];
    int r = (w << 6) + __builtin_ctzll(x);
    s->minr = r;
    int cell = s->bhead[r];
    s->bhead[r] = s->cell[cell].bnext;
    if (s->bhead[r] < 0) s->bmap[r >> 6] &= ~((u64)1 << (r & 63));
    s->hn--;
    s->cell[cell].inq = 0;
    return cell;
}

static inline void push_readers(Sim *s, int net) {
    for (int k = s->rd_off[net]; k < s->rd_off[net + 1]; k++) hpush(s, s->rd_idx[k]);
}

/* the value a transition fault leaves on a net: h / l come in as the driver's and are kept in raw */
__attribute__((noinline))
static void late_value(Sim *s, int f, const u64 *h, const u64 *l, u64 *nh, u64 *nl) {
    int W = s->W;
    u64 *r = s->raw + (size_t)f * 2 * W, *o = s->old + (size_t)f * 2 * W;
    for (int w = 0; w < W; w++) {
        u64 rh = h[w], rl = l[w], oh = o[w], ol = o[W + w];
        u64 m0 = s->M0[(size_t)f * W + w], m1 = s->M1[(size_t)f * W + w];
        r[w] = rh; r[W + w] = rl;
        if (!s->late) m0 = m1 = 0;
        nh[w] = (rh & ~(m0 | m1)) | (m0 & rh & oh) | (m1 & (rh | oh));
        nl[w] = (rl & ~(m0 | m1)) | (m0 & (rl | ol)) | (m1 & rl & ol);
    }
}

/* a cell's stored output: the net, or behind a transition fault the driver's own value */
static inline u64 *stored(Sim *s, const Cell *c) {
    return __builtin_expect(s->raw && c->fslot >= 0, 0) ? s->raw + (size_t)c->fslot * 2 * s->W : VH(s, c->out);
}

/* write a value into a net with fault mask slot f (-1: none); returns 1 if it changed */
static inline int set_net_f(Sim *s, int net, int f, const u64 *h, const u64 *l, u64 *chg) {
    int W = s->W, any = 0;
    u64 *H = VH(s, net), *L = H + W;
    u64 th[MAXW], tl[MAXW];
    if (f >= 0 && s->raw) { late_value(s, f, h, l, th, tl); h = th; l = tl; f = -1; }
    for (int w = 0; w < W; w++) {
        u64 nh = h[w], nl = l[w];
        if (f >= 0) {
            u64 m0 = s->M0[(size_t)f * W + w], m1 = s->M1[(size_t)f * W + w];
            nh = (nh & ~m0) | m1;
            nl = (nl & ~m1) | m0;
        }
        nh |= s->dead[w];
        nl |= s->dead[w];
        if (s->oscx) { u64 x = s->oscx[(size_t)net * W + w]; nh |= x; nl |= x; }
        u64 d = (nh ^ H[w]) | (nl ^ L[w]);
        if (d) {
            any = 1; H[w] = nh; L[w] = nl; if (chg) chg[w] |= d;
            if (s->rec) {
                u64 *nc = s->netchg + (size_t)net * W;
                int fresh = 1;
                for (int v = 0; v < W; v++) if (nc[v]) { fresh = 0; break; }
                if (fresh) s->touched[s->ntouched++] = net;
                nc[w] |= d;
            }
        }
    }
    return any;
}

static int set_net(Sim *s, int net, const u64 *h, const u64 *l, u64 *chg) {
    return set_net_f(s, net, s->fidx[net], h, l, chg);
}

static inline void push_out(Sim *s, const Cell *c) {
    for (int k = c->rd0; k < c->rd1; k++) hpush(s, s->rd_idx[k]);
}

/* keep Q where Q == D is a defined value, else X */
static inline void keep_or_x(u64 qh, u64 ql, u64 dh, u64 dl, u64 *rh, u64 *rl) {
    u64 eq = (qh & ~ql & dh & ~dl) | (ql & ~qh & dl & ~dh);
    *rh = (qh & eq) | ~eq;      /* X where not equal */
    *rl = (ql & eq) | ~eq;
}

/* a clock edge passes the faulty nets, after every flop has sampled and before any changes: what
 * was late has arrived, and the window that starts is at speed (edge 2) or slow (edge 1) */
__attribute__((noinline, cold))
static void pass_edge(Sim *s, u64 *chg) {
    int W = s->W;
    memcpy(s->old, s->raw, (size_t)s->nslot * 2 * W * 8);
    s->late = s->edge == 2;
    s->edge = 0;
    for (int f = 0; f < s->nslot; f++) {
        u64 h[MAXW], l[MAXW], *r = s->raw + (size_t)f * 2 * W;
        memcpy(h, r, (size_t)W * 8); memcpy(l, r + W, (size_t)W * 8);
        if (set_net_f(s, s->slot_net[f], f, h, l, chg)) push_readers(s, s->slot_net[f]);
    }
}

/* the flops' held-back values take effect together (non-blocking update); returns 1 when
 * that queued events */
static int flush(Sim *s, u64 *chg) {
    int n = s->npend, W = s->W;
    if (s->edge) pass_edge(s, chg);
    if (!n) return s->hn > 0;
    s->npend = 0;
    for (int k = 0; k < n; k++) {
        int ci = s->pend[k], j = s->dff_slot[ci];
        s->ispend[j] = 0;
        const Cell *c = s->cell + ci;
        if (set_net_f(s, c->out, c->fslot, s->PH + (size_t)j * W, s->PL + (size_t)j * W, chg)) push_out(s, c);
    }
    return s->hn > 0;
}

static void eval_cell(Sim *s, int ci, u64 *chg) {
    const Cell *c = s->cell + ci;
    int W = s->W, t = c->type;
    u64 nh[MAXW], nl[MAXW];
    const u64 *AH = VH(s, c->a), *AL = AH + W;
    switch (t) {
    case C_AND: {
        const u64 *BH = VH(s, c->b), *BL = BH + W;
        for (int w = 0; w < W; w++) { nh[w] = AH[w] & BH[w]; nl[w] = AL[w] | BL[w]; }
        break; }
    case C_OR: {
        const u64 *BH = VH(s, c->b), *BL = BH + W;
        for (int w = 0; w < W; w++) { nh[w] = AH[w] | BH[w]; nl[w] = AL[w] & BL[w]; }
        break; }
    case C_NOT:
        for (int w = 0; w < W; w++) { nh[w] = AL[w]; nl[w] = AH[w]; }
        break;
    case C_BUF:
        for (int w = 0; w < W; w++) { nh[w] = AH[w]; nl[w] = AL[w]; }
        break;
    case C_LATCH: {   /* a = E, b = D, out = Q */
        const u64 *DH = VH(s, c->b), *DL = DH + W;
        const u64 *QH = stored(s, c), *QL = QH + W;
        int slot = s->track ? s->st_slot[ci] : -1;
        for (int w = 0; w < W; w++) {
            u64 e1 = AH[w] & ~AL[w], e0 = AL[w] & ~AH[w], ex = AH[w] & AL[w];
            u64 kh, kl; keep_or_x(QH[w], QL[w], DH[w], DL[w], &kh, &kl);
            nh[w] = (e1 & DH[w]) | (e0 & QH[w]) | (ex & kh);
            nl[w] = (e1 & DL[w]) | (e0 & QL[w]) | (ex & kl);
            if (slot >= 0) {
                s->wr[(size_t)slot * W + w] |= e1;
                if (s->pw) s->pw[(size_t)slot * W + w] |= ~e0;
            }
        }
        break; }
    case C_DFF: {     /* a = C, b = E, c = D, out = Q: the new value is held back (flush) */
        int k = s->dff_slot[ci], slot = s->track ? s->st_slot[ci] : -1;
        const u64 *EH = VH(s, c->b), *EL = EH + W;
        const u64 *DH = VH(s, c->c), *DL = DH + W;
        u64 *AQH = stored(s, c), *AQL = AQH + W;
        u64 *PH = s->PH + (size_t)k * W, *PL = s->PL + (size_t)k * W;
        const u64 *QH = s->ispend[k] ? PH : AQH, *QL = s->ispend[k] ? PL : AQL;
        u64 *CQH = s->CQH + (size_t)k * W, *CQL = s->CQL + (size_t)k * W;
        int diff = 0;
        for (int w = 0; w < W; w++) {
            u64 c1 = AH[w] & ~AL[w], cx = AH[w] & AL[w];
            u64 q0 = CQL[w] & ~CQH[w], qx = CQH[w] & CQL[w];
            u64 cchg = (AH[w] ^ CQH[w]) | (AL[w] ^ CQL[w]);   /* a clock event happened */
            u64 defpos = cchg & q0 & c1;
            u64 posspos = (cchg & qx & c1) | cx;              /* X clock: may toggle unseen */
            u64 e1 = EH[w] & ~EL[w], e0 = EL[w] & ~EH[w];
            u64 kh, kl; keep_or_x(QH[w], QL[w], DH[w], DL[w], &kh, &kl);
            u64 take = defpos & e1;
            u64 kox = (defpos & ~e1 & ~e0) | (posspos & ~e0);
            u64 hold = ~(take | kox);
            nh[w] = (take & DH[w]) | (kox & kh) | (hold & QH[w]);
            nl[w] = (take & DL[w]) | (kox & kl) | (hold & QL[w]);
            diff |= (nh[w] != AQH[w]) | (nl[w] != AQL[w]);
            CQH[w] = AH[w]; CQL[w] = AL[w];
            if (slot >= 0) {
                s->wr[(size_t)slot * W + w] |= take;
                if (s->pw) s->pw[(size_t)slot * W + w] |= take | kox;
            }
        }
        if (diff || s->ispend[k]) {
            memcpy(PH, nh, (size_t)W * 8); memcpy(PL, nl, (size_t)W * 8);
            if (!s->ispend[k]) { s->ispend[k] = 1; s->pend[s->npend++] = ci; }
        }
        return; }
    default:
        return;
    }
    if (set_net_f(s, c->out, c->fslot, nh, nl, chg)) push_out(s, c);
}

/* Up to s->fair sweeps over the queued cells, returns 1 when all settled. A sweep goes through the
 * ranks once, so a change passes the whole depth in one sweep, and leaves a random quarter of the
 * cells for the next one. Plain rank order always takes the lowest cell first: in a loop of gates
 * that is closed only as a structure it can chase one glitch round for ever, where any mix of
 * gate delays ends it, and the cells above the loop wait.
 * A gate evaluated before its input gives a glitch that the settled values do not have, and a latch
 * or flop would store it (in any lane, next to one faulty lane that oscillates): storage is evaluated
 * only in a sweep that leaves no gate queued, flops first. Kept out of line: inlined, it slows
 * settle, which RTL netlists never leave, by 7%. */
__attribute__((noinline, cold))
static int sweep_random(Sim *s, u64 *chg) {
    int nw = (s->nr >> 6) + 1;
    for (int r = 0; r < s->fair; r++) {
        if (!s->hn && !flush(s, chg)) return 1;
        int held = 0, top = s->n_cells;   /* fbuf: gates for the next sweep from below, storage from above */
        for (int w = 0, from = 0; w < nw; ) {
            u64 x = s->bmap[w] & (~(u64)0 << (from & 63));
            if (!x) { w++; from = 0; continue; }
            int b = __builtin_ctzll(x), rk = (w << 6) + b, c = s->bhead[rk];
            s->bhead[rk] = -1;
            s->bmap[w] &= ~((u64)1 << b);
            while (c >= 0) {
                int next = s->cell[c].bnext;
                s->cell[c].inq = 0;
                s->hn--;
                if (s->cell[c].type >= C_LATCH) { s->fbuf[--top] = c; c = next; continue; }
                s->rng ^= s->rng << 13; s->rng ^= s->rng >> 7; s->rng ^= s->rng << 17;
                if ((s->rng >> 20 & 3) == 0) s->fbuf[held++] = c;
                else eval_cell(s, c, chg);
                c = next;
            }
            if (b == 63) { w++; from = 0; } else from = b + 1;
        }
        if (held || s->hn) {
            while (held) hpush(s, s->fbuf[--held]);
            while (top < s->n_cells) hpush(s, s->fbuf[top++]);
        } else {
            for (int k = top; k < s->n_cells; k++) if (s->cell[s->fbuf[k]].type == C_DFF) eval_cell(s, s->fbuf[k], chg);
            for (int k = top; k < s->n_cells; k++) if (s->cell[s->fbuf[k]].type != C_DFF) eval_cell(s, s->fbuf[k], chg);
        }
        s->minr = 0;
    }
    return !s->hn && !s->npend;
}

/* settle: until no event and no held-back flop value is left. Lanes that keep changing
 * past the limit are added to `dead` and set to X on every net. */
static void settle(Sim *s, u64 *dead, long limit) {
    int W = s->W;
    u64 chg[MAXW];
    long pops = 0;
    int strikes = 0;   /* rounds in which the fault-free lane still changed */
    while (s->hn || flush(s, NULL)) {
        int ci = hpop(s);
        if (pops < limit) { eval_cell(s, ci, NULL); pops++; continue; }
        if (s->fair) {
            hpush(s, ci);
            if (sweep_random(s, NULL)) return;
            /* what still changes in as many sweeps again oscillates */
            memset(chg, 0, sizeof chg);
            if (sweep_random(s, chg)) return;
            if (chg[0] & 1) { dead[0] |= 1; return; }
            for (int w = 0; w < W; w++) dead[w] |= chg[w];
            for (int n = 0; n < s->n_nets; n++)
                for (int w = 0; w < W; w++) { VH(s, n)[w] |= chg[w]; VL(s, n)[w] |= chg[w]; }
            for (int k = 0; k < s->n_cells; k++) hpush(s, k);
            pops = 0;
            continue;
        }
        /* past the limit: watch which lanes still change for one more round */
        memset(chg, 0, sizeof chg);
        long extra = 0;
        eval_cell(s, ci, chg);
        while ((s->hn || flush(s, chg)) && extra < 4L * s->n_cells) { eval_cell(s, hpop(s), chg); extra++; }
        if (!s->hn && !s->npend) return;   /* it did settle after all */
        if (s->osc_local) {
            /* record which nets still change, per lane, in one more round */
            if (!s->oscx) {   /* the first oscillation of this run */
                s->oscx = calloc((size_t)s->n_nets * W, 8);
                s->netchg = calloc((size_t)s->n_nets * W, 8);
                s->touched = malloc((size_t)s->n_nets * sizeof(int));
                if (!s->oscx || !s->netchg || !s->touched) { s->nomem = 1; return; }
            }
            for (int k = 0; k < s->ntouched; k++) memset(s->netchg + (size_t)s->touched[k] * W, 0, (size_t)W * 8);
            s->ntouched = 0;
            s->rec = 1;
            long extra2 = 0;
            u64 c2[MAXW]; memset(c2, 0, sizeof c2);
            while ((s->hn || flush(s, c2)) && extra2 < 4L * s->n_cells) { eval_cell(s, hpop(s), c2); extra2++; }
            s->rec = 0;
            if (!s->hn && !s->npend) return;
            if (c2[0] & 1) {
                /* local mode needs more rounds for the faulty lanes to calm down
                 * (only their oscillating nets go X): allow the fault-free lane 10 */
                if (++strikes >= 10) { dead[0] |= 1; return; }
            }
            for (int k = 0; k < s->ntouched; k++) {
                int n = s->touched[k];
                u64 *nc = s->netchg + (size_t)n * W, h[MAXW], l[MAXW];
                int any = 0;
                const u64 *cur = s->raw && s->fidx[n] >= 0 ? s->raw + (size_t)s->fidx[n] * 2 * W : VH(s, n);
                for (int w = 0; w < W; w++) {
                    u64 m = nc[w] & ~(w == 0 ? (u64)1 : 0);
                    s->oscx[(size_t)n * W + w] |= m;
                    s->osc[w] |= m;
                    h[w] = cur[w] | m;
                    l[w] = cur[W + w] | m;
                    any |= m != 0;
                }
                if (any && set_net(s, n, h, l, NULL)) push_readers(s, n);
            }
            pops = 0;
            continue;
        }
        /* oscillating lanes: X everywhere, then settle again. The fault-free
         * lane can still be changing only because oscillating lanes starved
         * its events (rank order): it is never set to X; it counts as
         * oscillating when it still changes after 3 rounds. */
        if (chg[0] & 1) {
            if (++strikes >= 3) { dead[0] |= 1; return; }   /* caller reports it */
            chg[0] &= ~(u64)1;
        }
        for (int w = 0; w < W; w++) dead[w] |= chg[w];
        for (int n = 0; n < s->n_nets; n++)
            for (int w = 0; w < W; w++) {
                VH(s, n)[w] |= chg[w];
                VL(s, n)[w] |= chg[w];
            }
        for (int k = 0; k < s->n_cells; k++) hpush(s, k);
        pops = 0;
    }
}

static void sim_free(Sim *s) {
    free(s->V); free(s->cell); free(s->CQH); free(s->CQL); free(s->PH); free(s->PL);
    free(s->ispend); free(s->pend); free(s->fidx); free(s->M0); free(s->M1);
    free(s->bhead); free(s->bmap);
    free(s->raw); free(s->old); free((void *)s->slot_net);
    free(s->oscx); free(s->netchg); free(s->touched); free(s->fbuf);
}

/* the power-up deposits: value h / l on the lanes of m; only_x: only where the net is X now */
static void deposit(Sim *s, int n_init, const int *init_net, const u64 *init_h, const u64 *init_l, const u64 *init_m,
                    int only_x) {
    int W = s->W;
    for (int k = 0; k < n_init; k++) {
        int n = init_net[k];
        u64 h[MAXW], l[MAXW];
        for (int w = 0; w < W; w++) {
            u64 m = init_m[(size_t)k * W + w];
            if (only_x) m &= VH(s, n)[w] & VL(s, n)[w];
            h[w] = (VH(s, n)[w] & ~m) | (init_h[(size_t)k * W + w] & m);
            l[w] = (VL(s, n)[w] & ~m) | (init_l[(size_t)k * W + w] & m);
        }
        if (set_net(s, n, h, l, NULL)) push_readers(s, n);
    }
}

/* One config (stimulus) for one batch of faults.
 *  in_nets[n_in]: input port nets; stim[n_steps * n_in] 0/1 bytes; sample[n_steps]
 *  out_nets[n_out]; fault lanes: lane k (1 .. n_faults) on fnet[k-1] with fpol[k-1]
 *  res[lane]: bit0 D, bit1 P (X where lane 0 has a definite value), bit2 timeout;
 *  golden written to gold[n_samples * n_out] (lane 0 values, 2 = X)
 * Power-up support (n_init / st_slot / detmap may be 0 / NULL):
 *  init_net[n_init] (storage Q nets), init_h / init_l / init_m [n_init * W]: deposited
 *    (value h / l on the lanes of m) after the faults settle, as the testbench's
 *    +PU deposits; tracking starts after them;
 *  st_slot[n_cells] (cell -> storage slot or -1), st_net[n_store] (slot -> Q net):
 *    wr[n_store * W] lanes in which the element was definitely written (latch enable
 *    exactly 1; flop clean 0 -> 1 clock edge with enable 1); pw (or NULL) lanes in which
 *    it was possibly written (latch enable not exactly 0; flop possible edge, enable not
 *    0); stq_h / stq_l [n_store * W] its value at the end;
 *  detmap[n_out * W]: lanes with a definite mismatch against lane 0 at output o
 *    (any sample; detected lanes keep accumulating).
 * init_step: the deposits are made before this step instead (after a config load: a half-loaded
 *  config can close loops, which a defined state would set ringing), on the nets still X then, and
 *  every cell is evaluated again: init_net may hold any net; from then on fair is on; 0: before the
 *  first.
 * fair: what does not settle soon is evaluated in random order (sweep_random) before it counts as
 *  oscillating: for netlists of standard cells, with loops that are closed only as a structure.
 * care[n_samples * n_out] (or NULL): 0, the output is not looked at in that sample.
 * edge[n_steps] (or NULL: stuck-at faults): transition faults, fpol 0 slow-to-rise, 1 slow-to-fall.
 *  Per step 0, no clock edge; 1, a clock edge that starts a slow window; 2, one that starts an
 *  at-speed window, in which the faulty net's change since the edge has not arrived. The step's
 *  inputs should change only the clock. Before the first edge the faults have no effect.
 * osc_local: 0, an oscillating lane is given up (X on every net); 1, only its oscillating
 *  nets are held at X. dump_h / dump_l (W = 1, or NULL): the final H / L of every net.
 * returns 0; -1 if the fault-free lane oscillated; -2 out of memory; -3 bad arguments.
 */
int fsim_run(int n_nets, int n_cells, int W,
             const int *type, const int *a, const int *b, const int *c, const int *out,
             const int *rank, const int *rd_off, const int *rd_idx, const int *dff_slot, int n_dff,
             const int *const_net, const int *const_val, int n_const,
             int n_in, const int *in_nets, int n_steps, const unsigned char *stim,
             const unsigned char *sample, int n_out, const int *out_nets,
             int n_faults, const int *fnet, const int *fpol,
             unsigned char *res, unsigned char *gold, int64_t limit,
             int n_init, const int *init_net, const u64 *init_h, const u64 *init_l, const u64 *init_m,
             const int *st_slot, int n_store, const int *st_net, u64 *wr, u64 *pw, u64 *stq_h, u64 *stq_l,
             u64 *detmap, int osc_local, u64 *dump_h, u64 *dump_l,
             int init_step, const unsigned char *care, int fair, const unsigned char *edge)
{
    if (W < 1 || W > MAXW || n_faults < 0 || n_faults > 64 * W - 1 || n_nets < 1 || n_cells < 0)
        return -3;
    Sim s;
    memset(&s, 0, sizeof s);
    s.n_nets = n_nets; s.n_cells = n_cells; s.W = W;
    s.rd_off = rd_off; s.rd_idx = rd_idx; s.dff_slot = dff_slot;
    s.osc_local = osc_local;
    s.rng = 88172645463325252ull;
    int64_t soon = limit < 8L * n_cells ? limit : 8L * n_cells;   /* then in random order (sweep_random) */
    if (fair) { s.fair = SWEEPS; limit = soon; }
    size_t nd = (size_t)(n_dff ? n_dff : 1);
    size_t nc = (size_t)(n_cells ? n_cells : 1);
    if (posix_memalign((void **)&s.V, 64, (size_t)n_nets * 2 * W * 8)) s.V = NULL;
    if (posix_memalign((void **)&s.cell, 64, nc * sizeof(Cell))) s.cell = NULL;
    s.CQH = malloc(nd * W * 8); s.CQL = malloc(nd * W * 8);
    s.PH = malloc(nd * W * 8); s.PL = malloc(nd * W * 8);
    s.fbuf = malloc(nc * sizeof(int));
    s.ispend = calloc(nd, 1); s.pend = malloc(nd * sizeof(int));
    s.fidx = malloc((size_t)n_nets * sizeof(int));
    s.M0 = calloc((size_t)(n_faults + 1) * W, 8); s.M1 = calloc((size_t)(n_faults + 1) * W, 8);
    s.nr = 1;
    for (int k = 0; k < n_cells; k++) if (rank[k] + 1 > s.nr) s.nr = rank[k] + 1;
    s.bhead = malloc((size_t)s.nr * sizeof(int));
    s.bmap = calloc((size_t)(s.nr >> 6) + 2, 8);
    if (!s.V || !s.cell || !s.CQH || !s.CQL || !s.PH || !s.PL || !s.ispend || !s.pend || !s.fidx ||
        !s.M0 || !s.M1 || !s.fbuf || !s.bhead || !s.bmap) {
        sim_free(&s);
        return -2;
    }
    u64 *raw = NULL;
    int *slot_net = NULL;
    if (edge) {   /* s.raw is set when the faults are applied */
        raw = malloc((size_t)(n_faults + 1) * 2 * W * 8);
        s.old = malloc((size_t)(n_faults + 1) * 2 * W * 8);
        slot_net = malloc((size_t)(n_faults + 1) * sizeof(int));
        if (!raw || !s.old || !slot_net) { free(raw); free(slot_net); sim_free(&s); return -2; }
    }
    for (int k = 0; k < s.nr; k++) s.bhead[k] = -1;
    for (int k = 0; k < n_cells; k++)
        s.cell[k] = (Cell){type[k], a[k], b[k], c[k], out[k], rank[k], rd_off[out[k]], rd_off[out[k] + 1], -1, 0, -1, 0};
    s.minr = 0;
    int lanes = 64 * W;
    u64 allX = ~(u64)0;
    memset(s.V, 0xff, (size_t)n_nets * 2 * W * 8);   /* all X */
    for (size_t i = 0; i < nd * W; i++) { s.CQH[i] = allX; s.CQL[i] = allX; }
    for (int n = 0; n < n_nets; n++) s.fidx[n] = -1;
    u64 ones[MAXW], zeros[MAXW], dead[MAXW];
    for (int w = 0; w < W; w++) { ones[w] = allX; zeros[w] = 0; dead[w] = 0; }
    s.dead = dead;
    u64 osc[MAXW]; memset(osc, 0, sizeof osc);
    s.osc = osc;
    /* constants */
    for (int k = 0; k < n_const; k++) {
        int n = const_net[k], v = const_val[k];
        for (int w = 0; w < W; w++) {
            VH(&s, n)[w] = (v == 1 || v == 2) ? allX : 0;
            VL(&s, n)[w] = (v == 0 || v == 2) ? allX : 0;
        }
    }
    /* t = 0: inputs 0, everything evaluated once */
    for (int i = 0; i < n_in; i++) set_net(&s, in_nets[i], zeros, ones, NULL);
    for (int k = 0; k < n_cells; k++) hpush(&s, k);
    settle(&s, dead, limit);
    /* t = 1 ns: faults */
    int nslot = 0;
    for (int k = 0; k < n_faults; k++) {
        int lane = k + 1, w = lane >> 6, bit = lane & 63, n = fnet[k];
        if (s.fidx[n] < 0) { if (slot_net) slot_net[nslot] = n; s.fidx[n] = nslot++; }
        u64 *m = fpol[k] ? s.M1 : s.M0;
        m[(size_t)s.fidx[n] * W + w] |= (u64)1 << bit;
    }
    for (int k = 0; k < n_cells; k++) s.cell[k].fslot = s.fidx[out[k]];
    s.raw = raw; s.slot_net = slot_net; s.nslot = nslot;
    for (int n = 0; n < n_nets; n++) {
        if (s.fidx[n] < 0) continue;
        u64 h[MAXW], l[MAXW];
        memcpy(h, VH(&s, n), (size_t)W * 8); memcpy(l, VL(&s, n), (size_t)W * 8);
        if (set_net(&s, n, h, l, NULL)) push_readers(&s, n);
    }
    settle(&s, dead, limit);
    /* power-up deposits, then tracking */
    if (n_init && init_step <= 0) { deposit(&s, n_init, init_net, init_h, init_l, init_m, 0); settle(&s, dead, limit); }
    if (st_slot) {
        s.st_slot = st_slot; s.wr = wr; s.pw = pw; s.track = 1;
        memset(wr, 0, (size_t)n_store * W * 8);
        if (pw) memset(pw, 0, (size_t)n_store * W * 8);
    }
    if (detmap) memset(detmap, 0, (size_t)n_out * W * 8);
    /* steps */
    u64 det[MAXW], xs[MAXW];
    for (int w = 0; w < W; w++) { det[w] = 0; xs[w] = 0; }
    const unsigned char *prev = NULL;
    int ns = 0, rc = 0;
    for (int t = 0; t < n_steps; t++) {
        const unsigned char *row = stim + (size_t)t * n_in;
        if (n_init && init_step > 0 && t == init_step) {
            deposit(&s, n_init, init_net, init_h, init_l, init_m, 1);
            s.fair = SWEEPS; limit = soon;
            for (int k = 0; k < n_cells; k++) hpush(&s, k);   /* a net's own cell has the last word */
            settle(&s, dead, limit);
        }
        for (int i = 0; i < n_in; i++) {
            if (prev && prev[i] == row[i]) continue;
            if (set_net(&s, in_nets[i], row[i] ? ones : zeros, row[i] ? zeros : ones, NULL))
                push_readers(&s, in_nets[i]);
        }
        prev = row;
        s.edge = edge ? edge[t] : 0;
        settle(&s, dead, limit);
        if (s.edge && flush(&s, NULL)) settle(&s, dead, limit);   /* it gave up before the edge passed */
        if (s.nomem) { rc = -2; break; }
        if (dead[0] & 1) { rc = -1; break; }
        if (sample[t]) {
            for (int o = 0; o < n_out; o++) {
                const u64 *H = VH(&s, out_nets[o]), *L = H + W;
                int g1 = (H[0] & 1) && !(L[0] & 1), g0 = (L[0] & 1) && !(H[0] & 1);
                gold[(size_t)ns * n_out + o] = g1 ? 1 : g0 ? 0 : 2;
                if (care && !care[(size_t)ns * n_out + o]) continue;
                if (!g1 && !g0) continue;   /* no definite fault-free value: nothing to see */
                for (int w = 0; w < W; w++) {
                    u64 live = ~dead[w] & ~det[w];
                    u64 d = g1 ? (L[w] & ~H[w]) : (H[w] & ~L[w]);
                    det[w] |= d & live;
                    xs[w] |= (H[w] & L[w]) & live;
                    if (detmap) detmap[(size_t)o * W + w] |= d & ~dead[w];
                }
            }
            ns++;
        }
    }
    for (int lane = 0; lane < lanes; lane++) {
        int w = lane >> 6; u64 bit = (u64)1 << (lane & 63);
        res[lane] = ((det[w] & bit) ? 1 : 0) | ((xs[w] & bit) ? 2 : 0) | (((dead[w] | osc[w]) & bit) ? 4 : 0);
    }
    if (dump_h && dump_l && W == 1) 
        for (int n = 0; n < n_nets; n++) { dump_h[n] = VH(&s, n)[0]; dump_l[n] = VL(&s, n)[0]; }
    if (stq_h && stq_l)
        for (int k = 0; k < n_store; k++)
            for (int w = 0; w < W; w++) {
                stq_h[(size_t)k * W + w] = VH(&s, st_net[k])[w];
                stq_l[(size_t)k * W + w] = VL(&s, st_net[k])[w];
            }
    sim_free(&s);
    return rc;
}
