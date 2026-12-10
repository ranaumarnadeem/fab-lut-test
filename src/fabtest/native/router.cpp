// fabtest native: the search state of the test config router (patterns/config/fab_router.Cfg).
//
// Nets are ids 0..n-1 in sorted name order (ties in the Dijkstra queue then break as the
// Python (distance, net name) heap does); muxes are ids in Graph.ids order. The graph:
// fixed edges a -> b with a cost (inter-tile wires, pass-throughs, BEL edges), their
// predecessor lists, per net the (mux, code) that read it, per mux the source net of
// every code (-1: a constant). Forbidden codes are checked in Python (Cfg.assign). The state: the selects
// (sel), the observed nets (obs, with a save / restore stack for point-to-point routes),
// the cut nets (constant LUT outputs: no input -> output edge) and the open-work costs.
// Every method follows the Python one it replaces step for step (same visiting order).
// Per-net and per-mux lists are flat arrays with offsets (cache locality).
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <cstdint>
#include <functional>
#include <utility>
#include <vector>

namespace py = pybind11;
using Edge = std::pair<int32_t, double>;
using Code = std::pair<int32_t, int32_t>;

// rows[0], rows[1], ... in one array; row i is v[off[i] .. off[i + 1])
template <class T> struct Rows {
    std::vector<int32_t> off{0};
    std::vector<T> v;
    Rows() = default;
    explicit Rows(const std::vector<std::vector<T>>& rows) {
        off.reserve(rows.size() + 1);
        for (auto& r : rows) {
            v.insert(v.end(), r.begin(), r.end());
            off.push_back((int32_t)v.size());
        }
    }
    int32_t size(int32_t i) const { return off[i + 1] - off[i]; }
    const T* begin(int32_t i) const { return v.data() + off[i]; }
    const T* end(int32_t i) const { return v.data() + off[i + 1]; }
};

class Router {
public:
    Router(int32_t n, std::vector<std::vector<Edge>> fixed, std::vector<std::vector<int32_t>> fixed_pred,
           std::vector<std::vector<Code>> readers, std::vector<int32_t> net_of, std::vector<int32_t> mux_of,
           std::vector<std::vector<int32_t>> src)
        : n_(n), fixed_(fixed), fixed_pred_(fixed_pred), readers_(readers), net_of_(std::move(net_of)),
          mux_of_(std::move(mux_of)), src_(src) {
        if ((int32_t)fixed.size() != n_ || (int32_t)fixed_pred.size() != n_ || (int32_t)readers.size() != n_ ||
            (int32_t)mux_of_.size() != n_ || src.size() != net_of_.size())
            throw py::value_error("Router: per-net tables must have n entries");
        m_ = (int32_t)net_of_.size();
        sel_.assign(m_, -1);
        obs_.assign(n_, 0);
        cut_.assign(n_, 0);
        open_mux_.assign(m_, 0);
        open_code_.assign(src_.v.size(), 0);
        seen_.assign(n_, 0);
        node_.assign(n_, Node{kInf, -1, -1, -1});
    }

    // ---------------------------------------------------------------- state
    void reset() {   // a new config: nothing selected, observed, cut or open
        std::fill(sel_.begin(), sel_.end(), -1);
        std::fill(obs_.begin(), obs_.end(), 0);
        std::fill(cut_.begin(), cut_.end(), 0);
        std::fill(open_mux_.begin(), open_mux_.end(), 0);
        std::fill(open_code_.begin(), open_code_.end(), 0);
        saved_.clear();
        last_end_ = -1;
    }
    int32_t sel_get(int32_t i) const { return sel_.at(i); }
    void sel_set(int32_t i, int32_t k) { sel_.at(i) = k; }
    void sel_del(int32_t i) { sel_.at(i) = -1; }
    bool obs_has(int32_t v) const { return v >= 0 && v < n_ && obs_[v]; }
    void obs_add(int32_t v) { if (v >= 0 && v < n_) obs_[v] = 1; }
    void push_obs(const std::vector<int32_t>& targets) {
        saved_.push_back(obs_);
        obs_.assign(n_, 0);
        for (int32_t v : targets) if (v >= 0 && v < n_) obs_[v] = 1;
    }
    void pop_obs() {
        if (saved_.empty()) throw py::value_error("Router.pop_obs: nothing saved");
        obs_ = std::move(saved_.back());
        saved_.pop_back();
    }
    void set_cut(const std::vector<int32_t>& nets) {
        cut_.assign(n_, 0);
        for (int32_t v : nets) if (v >= 0 && v < n_) cut_[v] = 1;
    }
    void add_cut(int32_t v) { if (v >= 0 && v < n_) cut_[v] = 1; }
    void del_cut(int32_t v) { if (v >= 0 && v < n_) cut_[v] = 0; }
    void set_open(const std::vector<Code>& codes, const std::vector<int32_t>& muxes) {
        std::fill(open_code_.begin(), open_code_.end(), 0);
        std::fill(open_mux_.begin(), open_mux_.end(), 0);
        for (auto& [i, k] : codes) {
            if (i < 0 || i >= m_ || k < 0 || k >= src_.size(i)) throw py::index_error("Router.set_open: no such code");
            open_code_[src_.off[i] + k] = 1;
        }
        for (int32_t i : muxes) open_mux_.at(i) = 1;
    }
    int32_t last_end() const { return last_end_; }
    // the state as id lists (pack: a native backbone copied into a Python Cfg)
    std::vector<int32_t> obs_list() const {
        std::vector<int32_t> out;
        for (int32_t v = 0; v < n_; ++v) if (obs_[v]) out.push_back(v);
        return out;
    }
    std::vector<int32_t> cut_list() const {
        std::vector<int32_t> out;
        for (int32_t v = 0; v < n_; ++v) if (cut_[v]) out.push_back(v);
        return out;
    }
    int32_t saved_depth() const { return (int32_t)saved_.size(); }
    // Graph.loop (route --opt loopedges=1): loop-only edges a -> b (combinational BEL ops of
    // other tiles), followed by reaches / path_muxes after the fixed and mux edges, never by
    // route / mark. An empty list: none (the default).
    void set_loop(const std::vector<std::vector<int32_t>>& e) {
        if (!e.empty() && (int32_t)e.size() != n_) throw py::value_error("Router.set_loop: n entries");
        loop_ = Rows<int32_t>(e);
        has_loop_ = !e.empty();
    }
    // Cfg._jit (route --opt jitter=N): a per-config cost added to every free mux in route;
    // an empty list: none (the default)
    void set_jitter(const std::vector<double>& j) {
        if (!j.empty() && (int32_t)j.size() != m_) throw py::value_error("Router.set_jitter: m entries");
        jit_ = j;
    }
    // Cfg._cc (route --opt novel=N): a per-config cost per (mux, code) of a free mux in route,
    // added after the jitter; an empty list: none (the default)
    void set_codecost(const std::vector<std::vector<double>>& c) {
        if (!c.empty()) {
            if ((int32_t)c.size() != m_) throw py::value_error("Router.set_codecost: m entries");
            for (int32_t i = 0; i < m_; ++i)
                if ((int32_t)c[i].size() != src_.size(i)) throw py::value_error("Router.set_codecost: fan-in entries");
        }
        cc_ = Rows<double>(c).v;   // indexed as src_
    }

    // ---------------------------------------------------------------- searches
    // Cfg._mark: every predecessor of v (fixed, or the selected source of v's mux) observed
    void mark(int32_t v) {
        if (v < 0 || v >= n_) return;
        auto& stack = stack_;
        stack.assign(1, v);
        while (!stack.empty()) {
            int32_t x = stack.back();
            stack.pop_back();
            if (!cut_[x])
                for (const int32_t* p = fixed_pred_.begin(x); p != fixed_pred_.end(x); ++p)
                    if (!obs_[*p]) { obs_[*p] = 1; stack.push_back(*p); }
            int32_t i = mux_of_[x];
            if (i >= 0 && sel_[i] >= 0) {
                int32_t p = src_.begin(i)[sel_[i]];
                if (p >= 0 && !obs_[p]) { obs_[p] = 1; stack.push_back(p); }
            }
        }
    }

    // Cfg.reaches: a reaches b over fixed edges (target not cut) and selected muxes
    bool reaches(int32_t a, int32_t b, int64_t cap) {
        if (a < 0 || a >= n_) return false;
        ++epoch_;
        seen_[a] = epoch_;
        int64_t nseen = 1;
        auto& stack = stack_;
        stack.assign(1, a);
        while (!stack.empty()) {
            int32_t v = stack.back();
            stack.pop_back();
            if (v == b) return true;
            if (cap && nseen > cap) return false;
            for (const Edge* e = fixed_.begin(v); e != fixed_.end(v); ++e) {
                int32_t t = e->first;
                if (cut_[t] || seen_[t] == epoch_) continue;
                seen_[t] = epoch_; ++nseen; stack.push_back(t);
            }
            for (const Code* r = readers_.begin(v); r != readers_.end(v); ++r) {
                if (sel_[r->first] != r->second) continue;
                int32_t t = net_of_[r->first];
                if (seen_[t] == epoch_) continue;
                seen_[t] = epoch_; ++nseen; stack.push_back(t);
            }
            if (has_loop_)
                for (const int32_t* t = loop_.begin(v); t != loop_.end(v); ++t) {
                    if (seen_[*t] == epoch_) continue;
                    seen_[*t] = epoch_; ++nseen; stack.push_back(*t);
                }
        }
        return false;
    }

    // Cfg.path_muxes: the selected muxes on a path a -> b (from b back to a), DFS order
    std::vector<int32_t> path_muxes(int32_t a, int32_t b) {
        std::vector<int32_t> out;
        if (a < 0 || a >= n_) return out;
        ++epoch_;
        seen_[a] = epoch_;
        auto& stack = stack_;
        stack.assign(1, a);
        node_[a].node = -1;
        while (!stack.empty()) {
            int32_t v = stack.back();
            stack.pop_back();
            if (v == b) {
                for (int32_t x = v; x >= 0; x = node_[x].node) {
                    int32_t i = mux_of_[x];
                    if (i >= 0 && sel_[i] >= 0) out.push_back(i);
                    if (x == a) break;
                }
                return out;
            }
            auto visit = [&](int32_t t) {
                if (seen_[t] == epoch_) return;
                seen_[t] = epoch_; node_[t].node = v; stack.push_back(t);
            };
            for (const Edge* e = fixed_.begin(v); e != fixed_.end(v); ++e) if (!cut_[e->first]) visit(e->first);
            for (const Code* r = readers_.begin(v); r != readers_.end(v); ++r)
                if (sel_[r->first] == r->second) visit(net_of_[r->first]);
            if (has_loop_) for (const int32_t* t = loop_.begin(v); t != loop_.end(v); ++t) visit(*t);
        }
        return out;
    }

    // Cfg.route: Dijkstra from start to the nearest observed net; None or the path's new
    // (mux, code) steps from start on. use_open: the open-work costs (set_open) apply;
    // cutfix (route --opt cutfix=1): no fixed edge into a cut net, as reaches / path_muxes
    py::object route(int32_t start, const std::vector<Code>& banned_list, int64_t cap, bool wires_only, bool use_open,
                     bool cutfix) {
        if (start < 0 || start >= n_) return py::none();
        for (int32_t v : touched_) node_[v] = Node{kInf, -1, -1, -1};
        touched_.clear();
        auto& pq = pq_;   // a binary heap, least (distance, net) first (std::priority_queue's steps)
        const std::greater<QE> after;
        pq.clear();
        node_[start].dist = 0.0; touched_.push_back(start);
        pq.push_back({0.0, start});
        int64_t pops = 0;
        while (!pq.empty()) {
            auto [d, v] = pq.front();
            std::pop_heap(pq.begin(), pq.end(), after);
            pq.pop_back();
            if (d > node_[v].dist) continue;
            ++pops;
            if (cap && pops > cap) return py::none();
            if (v != start && obs_[v]) {
                last_end_ = v;
                py::list path;
                std::vector<Code> rev;
                for (int32_t x = v; x != start; x = node_[x].node)
                    if (node_[x].mux >= 0) rev.push_back({node_[x].mux, node_[x].k});
                for (auto it = rev.rbegin(); it != rev.rend(); ++it) path.append(py::make_tuple(it->first, it->second));
                return std::move(path);
            }
            auto relax = [&](int32_t t, double c, int32_t mux, int32_t k) {
                double nd = d + c;
                Node& x = node_[t];
                if (nd < x.dist) {
                    if (x.dist == kInf) touched_.push_back(t);
                    x = Node{nd, v, mux, k};
                    pq.push_back({nd, t});
                    std::push_heap(pq.begin(), pq.end(), after);
                }
            };
            for (const Edge* e = fixed_.begin(v); e != fixed_.end(v); ++e)
                if (!(wires_only && e->second > 0) && !(cutfix && cut_[e->first])) relax(e->first, e->second, -1, -1);
            for (const Code* r = readers_.begin(v); r != readers_.end(v); ++r) {
                const int32_t i = r->first, k = r->second;
                bool is_banned = false;
                for (auto& bk : banned_list) if (bk.first == i && bk.second == k) { is_banned = true; break; }
                if (is_banned) continue;
                if (sel_[i] >= 0) {
                    if (sel_[i] == k) relax(net_of_[i], 0.0, -1, -1);
                } else {
                    double c = 1.0;
                    if (use_open && open_code_[src_.off[i] + k]) c = 0.4;
                    else if (use_open && open_mux_[i]) c = 4.0;
                    if (!jit_.empty()) c += jit_[i];
                    if (!cc_.empty()) c += cc_[src_.off[i] + k];
                    relax(net_of_[i], c, i, k);
                }
            }
        }
        return py::none();
    }

private:
    struct Node { double dist; int32_t node, mux, k; };   // route: distance and predecessor
    using QE = std::pair<double, int32_t>;
    static constexpr double kInf = 1e18;
    int32_t n_, m_;
    Rows<Edge> fixed_;
    Rows<int32_t> fixed_pred_;
    Rows<Code> readers_;
    std::vector<int32_t> net_of_, mux_of_;
    Rows<int32_t> src_;
    Rows<int32_t> loop_;
    bool has_loop_ = false;
    std::vector<double> jit_;
    std::vector<double> cc_;
    std::vector<int32_t> sel_;
    std::vector<char> obs_, cut_, open_mux_;
    std::vector<char> open_code_;   // indexed as src_
    std::vector<std::vector<char>> saved_;
    std::vector<uint32_t> seen_;
    uint32_t epoch_ = 0;
    std::vector<Node> node_;
    std::vector<int32_t> touched_, stack_;
    std::vector<QE> pq_;
    int32_t last_end_ = -1;
};

void init_router(py::module_& m) {
    py::class_<Router>(m, "Router")
        .def(py::init<int32_t, std::vector<std::vector<Edge>>, std::vector<std::vector<int32_t>>,
                      std::vector<std::vector<Code>>, std::vector<int32_t>, std::vector<int32_t>,
                      std::vector<std::vector<int32_t>>>())
        .def("reset", &Router::reset)
        .def("sel_get", &Router::sel_get)
        .def("sel_set", &Router::sel_set)
        .def("sel_del", &Router::sel_del)
        .def("obs_has", &Router::obs_has)
        .def("obs_add", &Router::obs_add)
        .def("push_obs", &Router::push_obs)
        .def("pop_obs", &Router::pop_obs)
        .def("set_cut", &Router::set_cut)
        .def("add_cut", &Router::add_cut)
        .def("del_cut", &Router::del_cut)
        .def("set_open", &Router::set_open)
        .def("last_end", &Router::last_end)
        .def("obs_list", &Router::obs_list)
        .def("cut_list", &Router::cut_list)
        .def("saved_depth", &Router::saved_depth)
        .def("set_loop", &Router::set_loop)
        .def("set_jitter", &Router::set_jitter)
        .def("set_codecost", &Router::set_codecost)
        .def("mark", &Router::mark)
        .def("reaches", &Router::reaches)
        .def("path_muxes", &Router::path_muxes)
        .def("route", &Router::route);
}
