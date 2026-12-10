// fabtest native: combinational loop check of a fabric config (model/fabric.break_loops).
//
// LoopGraph holds the dependency graph of all nets once (node = net, succ = the nets its
// value depends on, in the model's order); a loop-repair move changes the dependency of
// one mux output (set_succ). first_cycle() runs the same iterative Tarjan as
// sim/graph.tarjan (roots in index order, successors in list order) and returns the first
// strongly connected component that is a loop (more than one node, or a self loop), so
// the Python and native paths pick the same loop and make the same move.
// After one node of that loop changes (a repair move), the search is not run from the start:
// all it did before it reached that node did not read the node's successors, so it goes back
// to that point and continues (find_loop), with the same result as a new search.
//
// next_move() also picks the mux to move: of the muxes whose output is in that loop, whose
// selected input is in it too and which have codes left, the one with the smallest rank (the
// caller ranks by (fan-in, tile name, mux name), the order break_loops takes its min over).
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <cstdint>
#include <limits>
#include <utility>
#include <vector>

namespace py = pybind11;

class LoopGraph {
public:
    explicit LoopGraph(const std::vector<std::vector<int32_t>>& succ) : succ_(succ) {
        n_ = static_cast<int32_t>(succ_.size());
        for (auto& s : succ_)
            for (int32_t w : s)
                if (w < 0 || w >= n_) throw py::value_error("LoopGraph: successor out of range");
    }

    void set_succ(int32_t v, const std::vector<int32_t>& s) {
        if (v < 0 || v >= n_) throw py::value_error("LoopGraph.set_succ: node out of range");
        for (int32_t w : s)
            if (w < 0 || w >= n_) throw py::value_error("LoopGraph.set_succ: successor out of range");
        succ_[v] = s;
        if (dirty_ == -1) dirty_ = v;
        else if (dirty_ != v) dirty_ = -2;   // two nodes changed: the next search starts over
    }

    int32_t size() const { return n_; }

    // v depends on itself: a path of successors from v back to v (lutmodes.m8_modes, as _reaches)
    bool reaches_self(int32_t v) {
        if (v < 0 || v >= n_) throw py::value_error("LoopGraph.reaches_self: node out of range");
        if (seen_.size() != (size_t)n_) seen_.assign(n_, 0);
        ++epoch_;
        std::vector<int32_t> stack(succ_[v].begin(), succ_[v].end());
        while (!stack.empty()) {
            int32_t q = stack.back();
            stack.pop_back();
            if (q == v) return true;
            if (seen_[q] == epoch_) continue;
            seen_[q] = epoch_;
            for (int32_t w : succ_[q]) stack.push_back(w);
        }
        return false;
    }

    std::vector<int32_t> get_succ(int32_t v) const {
        if (v < 0 || v >= n_) throw py::value_error("LoopGraph.get_succ: node out of range");
        return succ_[v];
    }

    // first loop SCC in Tarjan emission order, empty if the graph is loop-free
    std::vector<int32_t> first_cycle() {
        std::vector<int32_t> comp;
        find_loop(comp);
        return comp;
    }

    // The muxes a loop-repair move can take (model/fabric.break_loops): mux m drives node[m], has
    // fan[m] codes, rank[m] (distinct), the input nodes src[off[m]..off[m+1]) (-1: a constant or
    // a net outside the graph), the selected code sel[m] (-1: none) and moves[m] moves so far.
    void set_muxes(const std::vector<int32_t>& node, const std::vector<int32_t>& fan,
                   const std::vector<int32_t>& rank, const std::vector<int32_t>& off,
                   const std::vector<int32_t>& src, const std::vector<int32_t>& sel,
                   const std::vector<int32_t>& moves) {
        size_t m = node.size();
        if (fan.size() != m || rank.size() != m || sel.size() != m || moves.size() != m ||
            off.size() != m + 1 || off[0] != 0 || (size_t)off[m] != src.size())
            throw py::value_error("LoopGraph.set_muxes: array sizes differ");
        for (size_t i = 0; i < m; ++i) {
            if (node[i] < 0 || node[i] >= n_) throw py::value_error("LoopGraph.set_muxes: node out of range");
            if (off[i + 1] < off[i]) throw py::value_error("LoopGraph.set_muxes: offsets not ascending");
        }
        for (int32_t s : src)
            if (s < -1 || s >= n_) throw py::value_error("LoopGraph.set_muxes: input out of range");
        mux_node_ = node; mux_fan_ = fan; mux_rank_ = rank; mux_off_ = off; mux_src_ = src;
        mux_sel_ = sel; mux_moves_ = moves;
        head_.assign(n_, -1);
        next_.assign(m, -1);
        for (size_t i = 0; i < m; ++i) {
            next_[i] = head_[node[i]];
            head_[node[i]] = (int32_t)i;
        }
    }

    // after a move: mux m now selects code sel and has moved `moves` times
    void set_mux(int32_t m, int32_t sel, int32_t moves) {
        if (m < 0 || (size_t)m >= mux_node_.size()) throw py::value_error("LoopGraph.set_mux: mux out of range");
        mux_sel_[m] = sel;
        mux_moves_[m] = moves;
    }

    // (mux, size of the first loop): the mux to move, -1 if the loop has none; size 0 if there is
    // no loop. Same loop as first_cycle(), then the candidate of the smallest rank.
    std::pair<int32_t, int32_t> next_move() {
        std::vector<int32_t> comp;
        if (!find_loop(comp)) return {-1, 0};
        if (mark_.size() != (size_t)n_) { mark_.assign(n_, 0); mepoch_ = 0; }
        if (++mepoch_ == 0) { std::fill(mark_.begin(), mark_.end(), 0); mepoch_ = 1; }
        for (int32_t v : comp) mark_[v] = mepoch_;
        int32_t best = -1, best_rank = std::numeric_limits<int32_t>::max();
        for (int32_t v : comp) {
            if ((size_t)v >= head_.size()) break;   // no muxes registered
            for (int32_t m = head_[v]; m >= 0; m = next_[m]) {
                if (mux_moves_[m] >= mux_fan_[m] - 1) continue;
                int32_t k = mux_sel_[m], lo = mux_off_[m];
                if (k < 0 || k >= mux_off_[m + 1] - lo) continue;
                int32_t s = mux_src_[lo + k];
                if (s < 0 || mark_[s] != mepoch_) continue;
                if (mux_rank_[m] < best_rank) { best_rank = mux_rank_[m]; best = m; }
            }
        }
        return {best, (int32_t)comp.size()};
    }

private:
    struct Frame { int32_t v; size_t it; };
    struct Low { int32_t time, node, old; };   // a lowered low-link; time: nodes found by then

    void discover(int32_t w, int32_t parent, size_t pit) {
        tstamp_[w] = tepoch_;
        tidx_[w] = tlow_[w] = (int32_t)order_.size();
        order_.push_back(w);
        parent_[w] = parent;
        pit_[w] = pit;
        stack_.push_back(w);
        ton_[w] = 1;
        work_.push_back({w, 0});
    }

    void lower(int32_t v, int32_t to) {
        if (to < tlow_[v]) {
            lows_.push_back({(int32_t)order_.size(), v, tlow_[v]});
            tlow_[v] = to;
        }
    }

    void start() {
        if (tstamp_.size() != (size_t)n_) {
            tstamp_.assign(n_, 0); tidx_.assign(n_, 0); tlow_.assign(n_, 0); ton_.assign(n_, 0);
            parent_.assign(n_, -1); pit_.assign(n_, 0);
            tepoch_ = 0;
        }
        if (++tepoch_ == 0) { std::fill(tstamp_.begin(), tstamp_.end(), 0); tepoch_ = 1; }
        stack_.clear();
        work_.clear();
        order_.clear();
        lows_.clear();
        root_ = -1;
    }

    // Back to the moment the last search found node j of the loop it returned (j's successors
    // are read only from then on). The loop's nodes found before j go back on the stack.
    void back_to(int32_t j) {
        const int32_t t = tidx_[j];
        for (size_t c = t; c < order_.size(); ++c) { tstamp_[order_[c]] = 0; ton_[order_[c]] = 0; }
        order_.resize(t);
        while (!lows_.empty() && lows_.back().time > t) {
            tlow_[lows_.back().node] = lows_.back().old;
            lows_.pop_back();
        }
        for (auto it = loop_.rbegin(); it != loop_.rend(); ++it)   // loop_: newest first
            if (tidx_[*it] < t) { stack_.push_back(*it); ton_[*it] = 1; }
        work_.clear();
        for (int32_t x = j; parent_[x] >= 0; x = parent_[x]) work_.push_back({parent_[x], pit_[x]});
        std::reverse(work_.begin(), work_.end());
        root_ = work_.empty() ? j : work_.front().v;
        discover(j, parent_[j], pit_[j]);
    }

    // Tarjan with roots in index order; true and the first loop SCC in `out` if there is one.
    // The per-node state is stamped with an epoch, so a call touches only the nodes it visits.
    bool find_loop(std::vector<int32_t>& out) {
        if (dirty_ >= 0 && std::find(loop_.begin(), loop_.end(), dirty_) != loop_.end()) back_to(dirty_);
        else start();
        dirty_ = -1;
        loop_.clear();
        while (true) {
            while (!work_.empty()) {
                Frame& f = work_.back();
                int32_t v = f.v;
                const auto& sv = succ_[v];
                bool advanced = false;
                while (f.it < sv.size()) {
                    int32_t w = sv[f.it++];
                    if (tstamp_[w] != tepoch_) {
                        discover(w, v, f.it);   // f may dangle after this: not used again
                        advanced = true;
                        break;
                    }
                    if (ton_[w]) lower(v, tidx_[w]);
                }
                if (advanced) continue;
                work_.pop_back();
                if (!work_.empty()) lower(work_.back().v, tlow_[v]);
                if (tlow_[v] == tidx_[v]) {
                    if (stack_.back() == v) {   // a single node: a loop only if it depends on itself
                        stack_.pop_back();
                        ton_[v] = 0;
                        for (int32_t w : succ_[v])
                            if (w == v) { loop_.assign(1, v); out = loop_; return true; }
                        continue;
                    }
                    while (true) {
                        int32_t w = stack_.back();
                        stack_.pop_back();
                        ton_[w] = 0;
                        loop_.push_back(w);
                        if (w == v) break;
                    }
                    out = loop_;
                    return true;
                }
            }
            do { ++root_; } while (root_ < n_ && tstamp_[root_] == tepoch_);
            if (root_ >= n_) return false;   // loop_ is empty: the next search starts over
            discover(root_, -1, 0);
        }
    }

    std::vector<std::vector<int32_t>> succ_;
    int32_t n_ = 0;
    std::vector<uint32_t> seen_;
    uint32_t epoch_ = 0;
    // find_loop state
    std::vector<uint32_t> tstamp_;
    std::vector<int32_t> tidx_, tlow_, stack_;
    std::vector<char> ton_;
    std::vector<Frame> work_;
    uint32_t tepoch_ = 0;
    // to resume it: nodes in the order found, each node's DFS parent and the parent's position
    // after the edge to it, the lowered low-links, the loop returned, the node changed since
    // (-1: none, -2: several)
    std::vector<int32_t> order_, parent_, loop_;
    std::vector<size_t> pit_;
    std::vector<Low> lows_;
    int32_t root_ = -1, dirty_ = -1;
    // loop-repair candidates
    std::vector<int32_t> mux_node_, mux_fan_, mux_rank_, mux_off_, mux_src_, mux_sel_, mux_moves_;
    std::vector<int32_t> head_, next_;
    std::vector<uint32_t> mark_;
    uint32_t mepoch_ = 0;
};

void init_router(py::module_& m);

PYBIND11_MODULE(_native, m) {
    m.doc() = "fabtest native routines (loop check, router search)";
    init_router(m);
    py::class_<LoopGraph>(m, "LoopGraph")
        .def(py::init<const std::vector<std::vector<int32_t>>&>())
        .def("set_succ", &LoopGraph::set_succ)
        .def("first_cycle", &LoopGraph::first_cycle)
        .def("reaches_self", &LoopGraph::reaches_self)
        .def("get_succ", &LoopGraph::get_succ)
        .def("set_muxes", &LoopGraph::set_muxes)
        .def("set_mux", &LoopGraph::set_mux)
        .def("next_move", &LoopGraph::next_move)
        .def("__len__", &LoopGraph::size);
}
