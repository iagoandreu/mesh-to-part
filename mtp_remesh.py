"""Mesh to Part - Organic Form by quad remesh. The fitting engine.

Runs in the external Python (numpy, scipy, trimesh, open3d, PyNanoInstantMeshes):

    python mtp_remesh.py job.json out.json

The one organic method. A field-aligned quad cage from Instant Meshes (about 3 %
extraordinary vertices, so the Form converts to a few hundred B-Rep faces, not
one per element) and its Catmull-Clark limit surface fitted to the mesh by dense
point-to-plane least squares in both directions. Everything after loading costs
in proportion to the cage, not to the input triangles: a 6.5 k and a 173 k
triangle femur both take about 10 s.

job['mode'] == 'measure' compares a tessellation of the finished body against the
source instead, so the report states what Fusion actually built.

Progress lines go to job['progress'] (one line, overwritten) for the add-in's
progress dialog; the add-in kills this process when the user cancels.
"""

import json
import os
import sys
import time

import numpy as np
import trimesh
from scipy.sparse import csr_matrix, diags, hstack, vstack
from scipy.sparse.linalg import LinearOperator, cg
from scipy.spatial import cKDTree

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mtp_organic as O          # subdivision / limit operators, TSM writer

PROGRESS = None


def progress(msg):
    if PROGRESS:
        try:
            with open(PROGRESS + '.part', 'w', encoding='utf-8') as fh:
                fh.write(msg)
            os.replace(PROGRESS + '.part', PROGRESS)
        except OSError:
            pass


def quiet(fn, *a, **k):
    """Instant Meshes prints its whole log on the C stdout; keep it off ours."""
    sys.stdout.flush()
    fd = os.dup(1)
    nul = os.open(os.devnull, os.O_WRONLY)
    os.dup2(nul, 1)
    try:
        return fn(*a, **k)
    finally:
        os.dup2(fd, 1)
        os.close(nul)
        os.close(fd)


def load(vpath, fpath):
    v = np.fromfile(vpath, np.float64).reshape(-1, 3)
    f = np.fromfile(fpath, np.int32).reshape(-1, 3)
    return trimesh.Trimesh(v, f, process=True)


class Surface(object):
    """Exact closest points on a triangle mesh (open3d's BVH)."""

    def __init__(self, mesh):
        import open3d as o3d
        self.o3d = o3d
        self.scene = o3d.t.geometry.RaycastingScene()
        self.scene.add_triangles(o3d.core.Tensor(np.asarray(mesh.vertices, np.float32)),
                                 o3d.core.Tensor(np.asarray(mesh.faces, np.uint32)))
        self.normals = np.asarray(mesh.face_normals, float)

    def closest(self, X):
        r = self.scene.compute_closest_points(self.o3d.core.Tensor(np.asarray(X, np.float32)))
        T = r['points'].numpy().astype(float)
        fi = r['primitive_ids'].numpy().astype(np.int64)
        return T, np.linalg.norm(T - X, axis=1), fi

    def distance(self, X):
        return self.scene.compute_distance(
            self.o3d.core.Tensor(np.asarray(X, np.float32))).numpy().astype(float)


# --------------------------------------------------------------------------- #
# cage
# --------------------------------------------------------------------------- #

def _edge_uses(faces):
    uses = {}
    for q in faces:
        for k in range(len(q)):
            e = (min(q[k], q[k - 1]), max(q[k], q[k - 1]))
            uses[e] = uses.get(e, 0) + 1
    return uses


def close_holes(V, faces):
    """Instant Meshes' extraction leaves a few holes in a closed input (8-70
    boundary edges on a femur or a hemipelvis, some pinched into figure-eights),
    and where they fall swings with the last bits of the input coordinates - the
    same scan can come back closed on one machine and open on another.

    Orient the cage, walk its boundary half-edges backwards (the winding a fill
    face needs), split a walk wherever it revisits a vertex so every pinched hole
    falls into simple loops, then close each loop: three or four sides with one
    face, more with a vertex at the loop centroid and a fan of quads round it
    (one triangle when the side count is odd). The fit pulls the new vertex onto
    the surface like any other. A non-manifold edge is left alone: the caller
    retries with another count. Returns (V, faces, holes closed)."""
    uses = _edge_uses(faces)
    if any(c > 2 for c in uses.values()):
        return V, faces, 0
    faces = O.orient_faces(faces)
    out = {}
    for q in faces:
        for k in range(len(q)):
            a, b = q[k - 1], q[k]
            if uses[(min(a, b), max(a, b))] == 1:
                out.setdefault(b, []).append(a)
    loops = []
    while out:
        s = next(iter(out))
        path, pos = [s], {s: 0}
        cur = s
        while True:
            nxt = out[cur].pop()
            if not out[cur]:
                del out[cur]
            if nxt in pos:
                i = pos[nxt]
                loops.append(path[i:])
                for v in path[i + 1:]:
                    del pos[v]
                del path[i + 1:]
                if nxt == s and not out.get(s):
                    break
            else:
                pos[nxt] = len(path)
                path.append(nxt)
            cur = nxt
            if cur not in out:
                break
    V = list(V)
    new = []
    for L in loops:
        n = len(L)
        if n < 3:
            return np.asarray(V, float), faces, 0
        if n <= 4:
            new.append(tuple(L))
            continue
        c = len(V)
        V.append(np.mean([V[i] for i in L], axis=0))
        for i in range(0, n - 1, 2):
            new.append((c, L[i], L[i + 1], L[(i + 2) % n]))
        if n % 2:
            new.append((c, L[n - 1], L[0]))
    return np.asarray(V, float), faces + new, len(loops)


def _find(par, x):
    while par[x] != x:
        par[x] = par[par[x]]
        x = par[x]
    return x


def split_pinches(V, faces, max_drop=0.01, min_piece=0):
    """Instant Meshes also leaves a few tiny closed pockets - two or three faces
    folded shut on themselves - hanging off the surface by a single vertex, and
    closing a pinched hole can make more. Fusion refuses such a cage outright
    ("invalid argument tsmDescription"). Give each fan of faces round a vertex its
    own copy of that vertex, then keep the largest connected piece; the pockets
    fall away. Returns (V, faces, dropped faces) or None when what would be
    dropped is more than `max_drop` of the cage. With `min_piece`, every piece of
    at least that many faces is kept, not just the largest: a vessel tree whose
    thin necks the quad remesh cuts comes back as several closed segments."""
    V = list(V)
    faces = [list(q) for q in faces]
    inc = {}
    for fi, q in enumerate(faces):
        for v in q:
            inc.setdefault(v, []).append(fi)
    for v, fs in inc.items():
        par = {f: f for f in fs}
        by_edge = {}
        for f in fs:
            q = faces[f]
            k = q.index(v)
            for w in (q[k - 1], q[(k + 1) % len(q)]):
                if w in by_edge:
                    a, b = _find(par, by_edge[w]), _find(par, f)
                    par[a] = b
                else:
                    by_edge[w] = f
        groups = {}
        for f in fs:
            groups.setdefault(_find(par, f), []).append(f)
        if len(groups) < 2:
            continue
        # the copies would sit on one point, where the surface touches itself;
        # Fusion refuses that, so each copy moves a third of the way into its fan
        p = np.asarray(V[v], float)
        for i, g in enumerate(groups.values()):
            ring = np.array([V[x] for f in g for x in faces[f] if x != v], float)
            q = p + (ring.mean(0) - p) / 3.0
            if i == 0:
                V[v] = q
                continue
            c = len(V)
            V.append(q)
            for f in g:
                faces[f] = [c if x == v else x for x in faces[f]]
    par = list(range(len(faces)))
    first = {}
    for fi, q in enumerate(faces):
        for k in range(len(q)):
            e = (min(q[k], q[k - 1]), max(q[k], q[k - 1]))
            if e in first:
                a, b = _find(par, first[e]), _find(par, fi)
                par[a] = b
            else:
                first[e] = fi
    comp = [_find(par, i) for i in range(len(faces))]
    size = {}
    for r in comp:
        size[r] = size.get(r, 0) + 1
    main = max(size, key=size.get)
    keep = {r for r, k in size.items() if r == main or (min_piece and k >= min_piece)}
    dropped = len(faces) - sum(size[r] for r in keep)
    if dropped > max_drop * len(faces):
        return None
    faces = [tuple(q) for q, r in zip(faces, comp) if r in keep]
    return np.asarray(V, float), faces, dropped


def separate_touching(V, faces):
    """Instant Meshes can leave two vertices that share no edge on the very same
    point: the surface touches itself there, which no crossing test sees and
    Fusion refuses. Move each of them a third of the way into its own fan."""
    V = np.asarray(V, float).copy()
    ring = {}
    for q in faces:
        for k, v in enumerate(q):
            ring.setdefault(v, set()).update((q[k - 1], q[(k + 1) % len(q)]))
    el = np.mean([np.linalg.norm(V[q[0]] - V[q[1]]) for q in faces])
    moved = 0
    for i, j in cKDTree(V).query_pairs(0.05 * el):
        if j in ring.get(i, ()):
            continue
        for v in (i, j):
            V[v] += (V[list(ring[v])].mean(0) - V[v]) / 3.0
        moved += 1
    return V, moved


def _vertex_manifold(faces, min_piece=0):
    """Every vertex's faces form one fan, closed all the way round."""
    nb = {}
    for q in faces:
        for k, v in enumerate(q):
            d = nb.setdefault(v, {})
            for w in (q[k - 1], q[(k + 1) % len(q)]):
                d[w] = d.get(w, 0) + 1
    for v, d in nb.items():
        if any(c != 2 for c in d.values()):
            return False
    split = split_pinches(np.zeros((max(nb) + 1, 3)), faces, max_drop=0.0,
                          min_piece=min_piece)
    return split is not None and len(split[0]) == max(nb) + 1


def quad_cage(mesh, quads, log=None, pieces=True):
    """One cage per connected shell (arteries, vessel trees, several bones in one
    mesh body): Instant Meshes keeps only the largest piece of a multi-shell
    input, so each shell is remeshed on its own, with its share of the quads by
    area, and the cages are joined. A single shell goes straight through."""
    parts = mesh.split(only_watertight=False)
    if len(parts) <= 1:
        return _quad_cage_shell(mesh, quads, log, pieces)
    if log is not None:
        log('%d separate shells: one cage each' % len(parts))
    area = float(sum(p.area for p in parts)) or 1.0
    Vs, Fs, n = [], [], 0
    for p in parts:
        V, faces = _quad_cage_shell(p, quads * float(p.area) / area, log, pieces)
        Vs.append(V)
        Fs.extend(tuple(i + n for i in q) for q in faces)
        n += len(V)
    return np.vstack(Vs), Fs


def _quad_cage_shell(mesh, quads, log=None, pieces=True):
    """Instant Meshes, about `quads` quads. Its extraction ends in one regular
    subdivision, so the vertex count asked for is a quarter of that. Small holes
    in its output are closed; if the cage is still not a closed 2-manifold, the
    target count is nudged and it runs again."""
    import pynanoinstantmeshes as pim
    Vin = np.asarray(mesh.vertices, np.float32)
    Fin = np.asarray(mesh.faces, np.uint32)
    # the last, finer tries are for thin tubes (small vessels) that collapse at
    # the requested density
    # Last resort, only after every single-piece try failed: vessels that narrow
    # below the element (distal arteries, 0.3-0.5 mm) are cut at the neck. Keep
    # every closed piece of 12+ faces; the gap at each neck shows in the
    # measured deviation.
    plan = ([(s, 0) for s in (1.0, 1.04, 0.96, 1.08, 0.92, 1.13, 1.5, 2.2, 3.2)]
            + ([(s, 12) for s in (3.2, 2.2, 1.5, 1.0)] if pieces else []))
    for scale, min_piece in plan:
        V, F = quiet(pim.remesh, Vin, Fin, max(50, int(quads * scale) // 4),
                     rosy=4, posy=4, smooth_iter=2, deterministic=True)
        V = np.asarray(V, float)
        faces = []
        for q in np.asarray(F):
            u = []
            for i in (int(x) for x in q):
                if not u or u[-1] != i:
                    u.append(i)
            if len(u) > 1 and u[0] == u[-1]:
                u.pop()
            if len(u) >= 3:
                faces.append(tuple(u))
        V, faces, holes = close_holes(V, faces)
        split = split_pinches(V, faces, max_drop=0.05 if min_piece else 0.01,
                              min_piece=min_piece)
        dropped = 0
        if split is not None:
            V, faces, dropped = split
        faces, _ = O.dissolve_doublets(faces)
        used = np.unique(np.concatenate([np.array(q) for q in faces]))
        remap = -np.ones(len(V), np.int64)
        remap[used] = np.arange(len(used))
        V = V[used]
        faces = [tuple(int(remap[i]) for i in q) for q in faces]
        ok = (split is not None and all(c == 2 for c in _edge_uses(faces).values())
              and _vertex_manifold(faces, min_piece))
        V, touching = separate_touching(V, faces)
        if log is not None and (holes or dropped or touching or not ok or scale != 1.0):
            log('cage x%.2f%s: %s, %d holes closed, %d pocket faces dropped, %d touching '
                'vertices parted' % (scale, ' (pieces)' if min_piece else '',
                                     'closed' if ok else 'still open, retrying',
                                     holes, dropped, touching))
        if ok:
            break
    else:
        raise RuntimeError('the quad remesh came back open; is the mesh closed?')
    faces = O.orient_faces(faces)
    # outward, piece by piece: orient_faces picks each piece's winding on its own
    tm = trimesh.Trimesh(V, np.array([(q[0], q[k - 1], q[k]) for q in faces
                                      for k in range(2, len(q))]), process=False)
    lab = np.repeat(np.arange(len(faces)), [len(q) - 2 for q in faces])
    comp = trimesh.graph.connected_component_labels(tm.face_adjacency, len(tm.faces))
    flip = set()
    for c in np.unique(comp):
        sel = comp == c
        if trimesh.Trimesh(V, tm.faces[sel], process=False).volume < 0:
            flip.update(lab[sel].tolist())
    faces = [tuple(reversed(q)) if i in flip else q for i, q in enumerate(faces)]
    pieces = len(np.unique(comp))
    if pieces > 1 and log is not None:
        log('WARNING: the cage is %d separate pieces: the mesh narrows below the '
            'element somewhere (thin vessel); the gaps show in the deviation' % pieces)
    return V, faces


def local_diameter(mesh, dmax, k=96):
    """Per vertex, the distance to the nearest vertex on the opposite wall
    (normals facing away), capped at dmax: the diameter of a vessel there."""
    P = np.asarray(mesh.vertices, float)
    N = np.asarray(mesh.vertex_normals, float)
    d, j = cKDTree(P).query(P, k=min(k, len(P)), distance_upper_bound=dmax)
    ok = np.isfinite(d)
    jj = np.where(ok, j, 0)
    opp = ok & (np.einsum('ij,ikj->ik', N, N[jj]) < -0.3)
    return np.where(opp, d, np.inf).min(1).clip(max=dmax)


def thicken_necks(mesh, dmin, smooth=10):
    """Push the wall outward wherever the mesh is thinner than `dmin` (vessels
    narrowing below the element, which the quad remesh cuts), blended into the
    surroundings. Returns (mesh, largest move in mm)."""
    delta = np.maximum(0.0, (dmin - local_diameter(mesh, dmin)) / 2.0)
    nb = mesh.vertex_neighbors
    for _ in range(smooth):
        delta = np.maximum(delta, 0.5 * delta
                           + 0.5 * np.array([delta[n].mean() if len(n) else 0.0
                                             for n in nb]))
    out = trimesh.Trimesh(mesh.vertices + delta[:, None] * mesh.vertex_normals,
                          mesh.faces, process=False)
    return out, float(delta.max())


def eval_operator(n, faces, levels):
    """Rows over the cage giving the limit points of the cage subdivided `levels`
    times - a dense, exact sample of the surface Fusion builds - and the
    triangles that connect them (outward)."""
    S = None
    f = [tuple(q) for q in faces]
    nn = n
    for _ in range(levels):
        Si, f = O.subdivision_matrix(nn, f)
        nn = Si.shape[0]
        S = Si if S is None else Si @ S
    tab = O.neighbours_from_quads(nn, f)
    qa = tuple(np.array([x[k] for x in f], np.int64) for k in range(4))
    L = O.limit_matrix(nn, qa, tab)
    E = (L @ S).tocsr() if S is not None else L.tocsr()
    fa = np.array(f, np.int64)
    tris = np.vstack([fa[:, [0, 1, 2]], fa[:, [0, 2, 3]]])
    return E, tris


def block3(M):
    Z = csr_matrix(M.shape)
    return vstack([hstack([M, Z, Z]), hstack([Z, M, Z]), hstack([Z, Z, M])]).tocsr()


def solve(M, r, x0):
    dg = M.diagonal()
    P = LinearOperator(M.shape, matvec=lambda x: x / dg)
    x, _info = cg(M, r, x0=x0, rtol=1e-7, maxiter=500, M=P)
    return x


def _vertex_normals(X, tris):
    fn = np.cross(X[tris[:, 1]] - X[tris[:, 0]], X[tris[:, 2]] - X[tris[:, 0]])
    vn = np.zeros_like(X)
    for k in range(3):
        np.add.at(vn, tris[:, k], fn)
    return vn / np.maximum(np.linalg.norm(vn, axis=1), 1e-12)[:, None]


def relax_cage(surf, V, faces, iters=10, w=0.5):
    """Tangential umbrella smoothing of the cage, each step projected back onto
    the mesh: Instant Meshes leaves crowded, skewed vertices whose limit surface
    folds before any fitting."""
    D = O.graph_laplacian(len(V), O.neighbours_from_quads(len(V), faces))
    P = np.asarray(V, float).copy()
    for _ in range(iters):
        _T, _d, fi = surf.closest(P)
        n = surf.normals[fi]
        L = -(D @ P)
        L -= (L * n).sum(1)[:, None] * n
        P = surf.closest(P + w * L)[0]
    return P


def unfold(C, faces, h, fc, D=None, rounds=30, w=0.5):
    """Laplacian smoothing of the control points within 2.5 elements of each
    fold, until the limit surface has none or `rounds` runs out."""
    if D is None:
        D = O.graph_laplacian(len(C), O.neighbours_from_quads(len(C), faces))
    C = C.copy()
    for _ in range(rounds):
        P = fc(C)
        if not len(P):
            return C, 0
        near = np.unique(np.concatenate(
            [np.array(x, int) for x in cKDTree(C).query_ball_point(P, 2.5 * h)]))
        C[near] -= w * (D @ C)[near]
    return C, len(fc(C))


def fit(mesh, surf, V, faces, h, fc=None, iters=6, mu=1e-3, alpha=0.05, beta=1.0,
        samples=60000, log=None, tag='', cos=0.3):
    """Control cage whose limit surface lies on the mesh.

    Point-to-plane both ways: every surface sample to its closest mesh point,
    and every mesh sample to its nearest surface sample - the second term is
    what stops the surface cutting across a ridge. A weak point-to-point term
    holds the samples from sliding, and a graph Laplacian on the control net
    keeps it tame. A pair whose normals disagree (cos below `cos`) is dropped:
    across a thin wall the closest point is often on the far sheet, and pulling
    to it folds the surface into itself.

    Each step is checked for folds (self-crossings and creases, see `folds`).
    Where it makes more than the cage had, the control points within 2.5
    elements of them do not move, and the step tapers to that over three rings
    (a hard edge between moved and held points makes a crease of its own); those
    points are also held smoother in the next solves. Over a wall thinner than
    the element the surface then stays off one face rather than folding."""
    n = len(V)
    fc = fc or FoldCheck(n, faces)
    E, tris = fc.E2, fc.T2
    D = O.graph_laplacian(n, O.neighbours_from_quads(n, faces))
    Db = block3(D)
    Y, fy = trimesh.sample.sample_surface(mesh, samples, seed=1)
    Ny = surf.normals[fy]
    Eb = block3(E)
    C = np.asarray(V, float).copy()
    W = np.zeros(n)
    for it in range(iters):
        progress('Fitting the surface%s (%d/%d)' % (tag, it + 1, iters))
        X = E @ C
        NX = _vertex_normals(X, tris)
        T, d, fi = surf.closest(X)
        Nt = surf.normals[fi]
        g1 = ((NX * Nt).sum(1) > cos).astype(float)
        A1 = hstack([diags(g1 * Nt[:, 0]) @ E, diags(g1 * Nt[:, 1]) @ E,
                     diags(g1 * Nt[:, 2]) @ E]).tocsr()
        b1 = g1 * (Nt * T).sum(1)
        _dd, j = cKDTree(X).query(Y, workers=-1)
        g2 = ((NX[j] * Ny).sum(1) > cos).astype(float)
        Ej = E[j]
        A2 = hstack([diags(g2 * Ny[:, 0]) @ Ej, diags(g2 * Ny[:, 1]) @ Ej,
                     diags(g2 * Ny[:, 2]) @ Ej]).tocsr()
        b2 = g2 * (Ny * Y).sum(1)
        GE = block3(diags(g1)) @ Eb
        bT = np.tile(g1, 3) * np.concatenate([T[:, 0], T[:, 1], T[:, 2]])
        w1, w2, w3 = 1.0 / len(X), beta / len(Y), alpha / len(X)
        M = (w1 * (A1.T @ A1) + w2 * (A2.T @ A2) + w3 * (GE.T @ GE)
             + (1.0 / n) * (Db.T @ block3(diags(mu + W)) @ Db)).tocsr()
        r = w1 * (A1.T @ b1) + w2 * (A2.T @ b2) + w3 * (GE.T @ bT)
        c = solve(M, r, np.concatenate([C[:, 0], C[:, 1], C[:, 2]]))
        step = np.column_stack([c[:n], c[n:2 * n], c[2 * n:]]) - C
        n0 = len(fc(C))
        t = np.ones(n)
        for _k in range(12):
            Ct = C + t[:, None] * step
            P = fc(Ct)
            if len(P) <= n0:
                break
            near = np.unique(np.concatenate(
                [np.array(x, int) for x in cKDTree(Ct).query_ball_point(P, 2.5 * h)]))
            t[near] = 0.0
            W[near] = np.clip(W[near] * 4.0, 1.0, 256.0)
            for _ in range(3):
                t = np.minimum(t, t - D @ t)
            t = np.clip(t, 0.0, 1.0)
        else:
            Ct, P = C, [0] * n0
        C = Ct
        if log:
            log('  fit %d/%d: surface to mesh mean %.4f max %.3f mm, %d control points '
                'held back, %d folds' % (it + 1, iters, d.mean(), d.max(),
                                         int((t < 1).sum()), len(P)))
    return C


def offset_cage(C, faces, d, mu=1e-3):
    """The same cage refitted so its limit surface is the exact normal offset of
    the fitted one by d mm: correspondence is by parameter, so it is one linear
    solve per coordinate."""
    n = len(C)
    E, tris = eval_operator(n, faces, 2)
    X = E @ C
    N = trimesh.Trimesh(X, tris, process=False).vertex_normals
    T = X + d * N
    D = O.graph_laplacian(n, O.neighbours_from_quads(n, faces))
    M = (E.T @ E / len(X) + (mu / n) * (D.T @ D)).tocsr()
    out = np.empty_like(C)
    for k in range(3):
        out[:, k] = solve(M, E.T @ T[:, k] / len(X), C[:, k])
    return out


# --------------------------------------------------------------------------- #
# measuring
# --------------------------------------------------------------------------- #

def stats(d):
    return {'max': float(d.max()), 'p99': float(np.percentile(d, 99)),
            'p95': float(np.percentile(d, 95)), 'rms': float(np.sqrt((d ** 2).mean()))}


def worst_spots(P, d, above, count=4):
    """Where the largest deviations are: the worst point of each cluster of points
    over `above`, clusters 5 mm apart, worst first."""
    k = d > above
    if not k.any():
        return []
    Q, dq = P[k], d[k]
    order = np.argsort(-dq)
    spots = []
    for i in order:
        if all(np.linalg.norm(Q[i] - s[0]) > 5.0 for s in spots):
            spots.append((Q[i], dq[i], int(((np.linalg.norm(Q - Q[i], axis=1) < 5.0)).sum())))
            if len(spots) >= count:
                break
    return [{'at_mm': [round(float(x), 2) for x in p], 'dev_mm': round(float(v), 3),
             'points': c} for p, v, c in spots]


def compare(part, mesh, samples=200000, far=None):
    """Both directions between two triangle meshes: part -> mesh and mesh -> part,
    over area-uniform samples plus the vertices. With `far`, the second value
    returned is the sample points further apart than that."""
    pa = np.vstack([trimesh.sample.sample_surface(part, samples, seed=3)[0], part.vertices])
    pb = np.vstack([trimesh.sample.sample_surface(mesh, samples, seed=4)[0], mesh.vertices])
    d1 = Surface(mesh).distance(pa)
    d2 = Surface(part).distance(pb)
    s1, s2 = stats(d1), stats(d2)
    worst = max(s1['p99'], s2['p99'])
    P, d = np.vstack([pa, pb]), np.concatenate([d1, d2])
    out = {'part_to_mesh': s1, 'mesh_to_part': s2,
           'worst_p99': worst, 'worst_max': max(s1['max'], s2['max']),
           'spots': worst_spots(P, d, max(0.3, 3.0 * worst))}
    return out if far is None else (out, P[d > far])


def refine_cage(C, faces, sel):
    """Split the faces in `sel` into quads around a face point and edge points
    (one Catmull-Clark step, positions by averaging only: the fit that follows
    moves them). A neighbour that is not split gains the midpoint of each edge it
    shares with a split face and becomes a pentagon or hexagon, which the TSM
    format and the subdivision operators take as they are.

    This is how a wall thinner than the element gets followed: the fit cannot
    bend a coarse cage around it without folding, a finer one only there can,
    without paying for a finer cage everywhere."""
    P = [np.asarray(x, float) for x in C]
    ep = {}

    def mid(a, b):
        k = (a, b) if a < b else (b, a)
        if k not in ep:
            ep[k] = len(P)
            P.append(0.5 * (P[a] + P[b]))
        return ep[k]
    for f in sel:
        q = faces[f]
        for k in range(len(q)):
            mid(q[k], q[(k + 1) % len(q)])
    out = []
    for fi, q in enumerate(faces):
        n = len(q)
        if fi in sel:
            c = len(P)
            P.append(np.mean([P[i] for i in q], axis=0))
            out.extend((q[k], mid(q[k], q[(k + 1) % n]), c, mid(q[k - 1], q[k]))
                       for k in range(n))
        else:
            r = []
            for k in range(n):
                a, b = q[k], q[(k + 1) % n]
                r.append(a)
                e = ep.get((a, b) if a < b else (b, a))
                if e is not None:
                    r.append(e)
            out.append(tuple(r))
    return np.array(P), out


def limit_mesh(C, faces, levels=3):
    E, tris = eval_operator(len(C), faces, levels)
    return trimesh.Trimesh(E @ C, tris, process=False)


def crossing_points(V, T):
    """Midpoints of the edges of a triangle mesh that pierce one of its own
    triangles not touching either end: one BVH ray cast per edge, a second or two
    where a pairwise triangle test takes minutes. Any means the surface crosses
    itself, which Fusion answers with a T-Spline and no body."""
    import open3d as o3d
    V = np.asarray(V, np.float32)
    T = np.asarray(T, np.int64)
    sc = o3d.t.geometry.RaycastingScene()
    sc.add_triangles(o3d.core.Tensor(V), o3d.core.Tensor(T.astype(np.uint32)))
    E = np.unique(np.sort(np.vstack([T[:, [0, 1]], T[:, [1, 2]], T[:, [2, 0]]]), axis=1),
                  axis=0)
    a = V[E[:, 0]]
    d = V[E[:, 1]] - a
    L = np.linalg.norm(d, axis=1)
    keep = L > 0
    E, a, d, L = E[keep], a[keep], d[keep] / L[keep, None], L[keep]
    r = sc.list_intersections(o3d.core.Tensor(np.hstack([a, d]).astype(np.float32)))
    ids = r['ray_ids'].numpy()
    t = r['t_hit'].numpy()
    tri = T[r['primitive_ids'].numpy()]
    inside = (t > 1e-4 * L[ids]) & (t < L[ids] * (1 - 1e-4))
    touch = (tri == E[ids, 0][:, None]).any(1) | (tri == E[ids, 1][:, None]).any(1)
    ids = np.unique(ids[inside & ~touch])
    return 0.5 * (V[E[ids, 0]] + V[E[ids, 1]]).astype(float)


def crossings(V, T):
    return len(crossing_points(V, T))


def tri_adjacency(T):
    """The two triangles on each interior edge, and the edge."""
    T = np.asarray(T, np.int64)
    e = np.sort(np.vstack([T[:, [0, 1]], T[:, [1, 2]], T[:, [2, 0]]]), axis=1)
    t = np.tile(np.arange(len(T)), 3)
    o = np.lexsort((e[:, 1], e[:, 0]))
    e, t = e[o], t[o]
    same = (e[1:] == e[:-1]).all(1)
    return t[:-1][same], t[1:][same], e[:-1][same]


def crease_points(X, T, adj, lim=-0.3):
    """Midpoints of the edges where the surface turns back on itself: the two
    triangles' normals more than about 107 degrees apart. Such a pleat crosses
    nothing, yet Fusion makes no body from it either; see FoldCheck."""
    a, b, e = adj
    T = np.asarray(T)
    n = np.cross(X[T[:, 1]] - X[T[:, 0]], X[T[:, 2]] - X[T[:, 0]])
    n /= np.maximum(np.linalg.norm(n, axis=1), 1e-12)[:, None]
    bad = (n[a] * n[b]).sum(1) < lim
    return 0.5 * (X[e[bad, 0]] + X[e[bad, 1]])


class FoldCheck:
    """Where the limit surface of a cage over these faces folds: edges of the
    twice-subdivided surface that cross it, and creases of the three-times
    subdivided one. Creases are judged one level finer because a tight but
    smooth bend reads as a crease at two levels: Fusion took a cage at -0.66
    there (-0.15 at three) and refused one at -0.50 (-0.82 at three)."""

    def __init__(self, n, faces):
        self.E2, self.T2 = eval_operator(n, faces, 2)
        self.E3, self.T3 = eval_operator(n, faces, 3)
        self.adj3 = tri_adjacency(self.T3)

    def __call__(self, C):
        return np.vstack([crossing_points(self.E2 @ C, self.T2),
                          crease_points(self.E3 @ C, self.T3, self.adj3)])


# --------------------------------------------------------------------------- #
# the job
# --------------------------------------------------------------------------- #

def auto_element(area_mm2, quads=8000):
    """Element edge for about `quads` quads, kept between 0.8 and 6 mm."""
    return float(np.clip(np.sqrt(area_mm2 / quads), 0.8, 6.0))


def run(job, log):
    t0 = time.time()
    progress('Reading the mesh')
    mesh = load(job['v'], job['f'])
    if not mesh.is_watertight and len(mesh.faces) > 100:
        parts = mesh.split(only_watertight=False)
        keep = [p for p in parts if len(p.faces) >= 0.01 * len(mesh.faces)]
        if len(keep) < len(parts):
            log('dropped %d stray shells (%d triangles)'
                % (len(parts) - len(keep), len(mesh.faces) - sum(len(p.faces) for p in keep)))
            mesh = trimesh.util.concatenate(keep)
    if not mesh.is_watertight and job.get('fill_gaps', True):
        trimesh.repair.fill_holes(mesh)
        log('open boundaries filled')
    if not mesh.is_watertight:
        raise RuntimeError('the mesh is not closed (watertight) and its holes could not '
                           'be filled; repair it first (Mesh > Repair)')
    surf = Surface(mesh)
    area = float(mesh.area)
    h = float(job.get('element_mm') or 0.0) or auto_element(area)
    budget = float(job.get('budget_mm') or 0.0)
    max_s = float(job.get('time_max_s', 300.0))
    # deviations above this are local (thin walls, sharp ridges): a finer cage
    # only there fixes them, see refine_cage
    far = max(0.3, 3.0 * budget)
    log('mesh %d triangles, %.0f mm2, element %.2f mm' % (len(mesh.faces), area, h))
    tries = []
    best = None
    while True:
        t1 = time.time()
        progress('Quad remesh, element %.2f mm' % h)
        try:
            V, faces = quad_cage(mesh, area / (h * h), log, pieces=False)
        except RuntimeError:
            # thin vessels: thicken the necks just enough for one closed cage;
            # only if that fails, a cage of separate pieces (gaps at the necks)
            V = None
            for fac in (1.25, 1.5, 2.0, 2.5):
                progress('Thickening thin necks to %.2f mm' % (fac * h))
                tm, moved = thicken_necks(mesh, fac * h)
                try:
                    V, faces = quad_cage(tm, area / (h * h), log, pieces=False)
                except RuntimeError:
                    continue
                log('WARNING: thin necks thickened to %.2f mm diameter so the part '
                    'stays continuous (wall moved up to %.2f mm there)' % (fac * h, moved))
                mesh, surf = tm, Surface(tm)
                break
            if V is None:
                V, faces = quad_cage(mesh, area / (h * h), log)
        val = np.bincount(np.concatenate([np.array(q) for q in faces]), minlength=len(V))
        star = int((val != 4).sum())
        log('cage: %d quads, %d vertices, %d extraordinary (%.1f %%)'
            % (len(faces), len(V), star, 100.0 * star / len(V)))
        progress('Relaxing the cage, element %.2f mm' % h)
        V = relax_cage(surf, V, faces)
        fc = FoldCheck(len(V), faces)
        V, nf = unfold(V, faces, h, fc)
        if nf:
            log('cage: %d folds left after relaxing' % nf)
        C = fit(mesh, surf, V, faces, h, fc, log=log, tag=', element %.2f mm' % h)
        progress('Measuring, element %.2f mm' % h)
        X3 = fc.E3 @ C
        cmp_, farp = compare(trimesh.Trimesh(X3, fc.T3, process=False), mesh, far=far)
        progress('Checking for self-intersection, element %.2f mm' % h)
        nx = len(crossing_points(fc.E2 @ C, fc.T2))
        nc = len(crease_points(X3, fc.T3, fc.adj3))
        dt = time.time() - t1
        row = {'element_mm': round(h, 3), 'quads': len(faces), 'extraordinary': star,
               'p99_mm': round(cmp_['worst_p99'], 4), 'max_mm': round(cmp_['worst_max'], 3),
               'crossings': nx, 'creases': nc, 'secs': round(dt, 1)}
        tries.append(row)
        log('element %.2f mm: p99 %.4f max %.3f mm, %d self-crossings, %d creases, in %.1f s'
            % (h, cmp_['worst_p99'], cmp_['worst_max'], nx, nc, dt))
        key = (nx + nc > 0, cmp_['worst_p99'])
        if best is None or key < best[5]:
            best = (C, faces, cmp_, h, star, key, farp, fc)
        spent = time.time() - t0
        clean = not best[5][0]
        # a finer cage costs about twice this one; only if it fits in time_max_s.
        # Over a wall thinner than the element the fit holds back rather than
        # fold, so a finer cage is what brings such a spot within the budget
        if h <= 0.8:
            break
        # close to the budget, what is left is mostly local: refine below instead
        if clean and (not budget or best[5][1] <= 1.25 * budget):
            break
        if spent + 2.2 * dt > max_s:
            break
        # Instant Meshes gives a different cage for a slightly different count,
        # so a folded try is retried a little finer rather than a full step
        h = max(0.8, h * (0.72 if clean else 0.9))

    C, faces, cmp_, h, star, key, farp, fc = best
    hl, dt = h, tries[-1]['secs']
    for rnd in range(3):
        if key[0] or not len(farp) or time.time() - t0 + 1.2 * dt > max_s:
            break
        t1 = time.time()
        near = set()
        for lst in cKDTree(C).query_ball_point(farp, hl):
            near.update(lst)
        sel = {i for i, q in enumerate(faces) if any(v in near for v in q)}
        progress('Refining %d faces around thin walls (%d)' % (len(sel), rnd + 1))
        C2, f2 = refine_cage(C, faces, sel)
        hl *= 0.5
        fc2 = FoldCheck(len(C2), f2)
        C2, _nf = unfold(C2, f2, hl, fc2)
        C2 = fit(mesh, surf, C2, f2, hl, fc2, iters=4, log=log,
                 tag=', refining (%d)' % (rnd + 1))
        progress('Measuring the refined surface (%d)' % (rnd + 1))
        X3 = fc2.E3 @ C2
        cmp2, farp2 = compare(trimesh.Trimesh(X3, fc2.T3, process=False), mesh, far=far)
        nx = len(crossing_points(fc2.E2 @ C2, fc2.T2))
        nc = len(crease_points(X3, fc2.T3, fc2.adj3))
        dt = time.time() - t1
        val = np.bincount(np.concatenate([np.array(q) for q in f2]), minlength=len(C2))
        tries.append({'element_mm': round(hl, 3), 'refined_faces': len(sel), 'quads': len(f2),
                      'extraordinary': int((val != 4).sum()),
                      'p99_mm': round(cmp2['worst_p99'], 4),
                      'max_mm': round(cmp2['worst_max'], 3), 'crossings': nx, 'creases': nc,
                      'secs': round(dt, 1)})
        ok = (not nx and not nc and cmp2['worst_max'] < cmp_['worst_max']
              and cmp2['worst_p99'] <= 1.1 * cmp_['worst_p99'])
        log('refined %d faces to %.2f mm: p99 %.4f max %.3f mm, %d self-crossings, '
            '%d creases, in %.1f s%s' % (len(sel), hl, cmp2['worst_p99'], cmp2['worst_max'],
                                         nx, nc, dt, '' if ok else '; not kept'))
        if not ok:
            break
        C, faces, cmp_, farp, star = C2, f2, cmp2, farp2, int((val != 4).sum())
    if key[0]:
        raise RuntimeError(
            'the fitted surface folds into itself (%d crossings and %d creases at the '
            'finest element tried, %.2f mm), so Fusion would not make a body from it. '
            'This happens on thin walls; try another element size, or use the faceted '
            'method.' % (tries[-1]['crossings'], tries[-1]['creases'],
                         tries[-1]['element_mm']))
    offset = float(job.get('offset_mm') or 0.0)
    off_rep = None
    if offset:
        progress('Offsetting the surface by %+.3f mm' % offset)
        base = limit_mesh(C, faces)
        C = offset_cage(C, faces, offset)
        moved = limit_mesh(C, faces)
        dd = Surface(base).distance(moved.vertices)
        off_rep = {'asked_mm': offset, 'mean_mm': float(dd.mean()), 'min_mm': float(dd.min()),
                   'max_mm': float(dd.max())}
        log('offset %+.3f mm: achieved mean %.4f min %.4f max %.4f mm'
            % (offset, dd.mean(), dd.min(), dd.max()))
    quads_only = [q for q in faces if len(q) == 4]
    qa = tuple(np.array([q[k] for q in quads_only], np.int64) for k in range(4))
    folded, _l = O.folded_quads(C, qa)
    with open(job['tsm'], 'w', encoding='utf-8') as fh:
        fh.write(O.write_tsm(C * 0.1, faces))
    lm = limit_mesh(C, faces, 2)
    return {'tsm': job['tsm'], 'element_mm': h, 'quads': len(faces), 'cage_vertices': len(C),
            'extraordinary': star, 'folded_quads': int(folded.sum()), 'tries': tries,
            'engine_check': cmp_, 'offset': off_rep, 'triangles_in': int(len(mesh.faces)),
            'mesh_volume_mm3': float(mesh.volume), 'surface_volume_mm3': float(lm.volume),
            'secs': round(time.time() - t0, 1)}


def run_measure(job, log):
    progress('Measuring the body against the mesh')
    part = load(job['part_v'], job['part_f'])
    mesh = load(job['v'], job['f'])
    out = compare(part, mesh)
    out['part_volume_mm3'] = float(part.volume) if part.is_watertight else None
    out['mesh_volume_mm3'] = float(mesh.volume)
    return out


def main():
    global PROGRESS
    job = json.load(open(sys.argv[1], encoding='utf-8'))
    PROGRESS = job.get('progress')
    lines = []

    def log(msg):
        lines.append(msg)

    try:
        res = run_measure(job, log) if job.get('mode') == 'measure' else run(job, log)
        res['ok'] = True
    except Exception:
        import traceback
        res = {'ok': False, 'error': traceback.format_exc()}
    res['log'] = lines
    with open(sys.argv[2] + '.part', 'w', encoding='utf-8') as fh:
        json.dump(res, fh)
    os.replace(sys.argv[2] + '.part', sys.argv[2])


if __name__ == '__main__':
    main()
