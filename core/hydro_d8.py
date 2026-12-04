"""Pure-NumPy D8 hydrology kernels (no QGIS / GDAL dependency => unit-testable anywhere).

Extracted from ``algorithms/auto_utm_catchment.py`` (v1.5.10) without behavioural changes.
"""

from __future__ import annotations

from collections import deque
import math

import numpy as np

# ESRI D8 Encoding: 1=E, 2=SE, 4=S, 8=SW, 16=W, 32=NW, 64=N, 128=NE
D8_OFFSETS = [
    (0, 1, 1, 1.0),
    (1, 1, 2, math.sqrt(2.0)),
    (1, 0, 4, 1.0),
    (1, -1, 8, math.sqrt(2.0)),
    (0, -1, 16, 1.0),
    (-1, -1, 32, math.sqrt(2.0)),
    (-1, 0, 64, 1.0),
    (-1, 1, 128, math.sqrt(2.0)),
]
CODE_TO_DELTA = {code: (dr, dc) for dr, dc, code, _ in D8_OFFSETS}

# GRASS r.watershed drainage direction (1..8 CCW from East; negative = off-grid/depression) -> ESRI D8
GRASS_TO_ESRI_D8 = {
    1: 128,  # NE
    2: 64,   # N
    3: 32,   # NW
    4: 16,   # W
    5: 8,    # SW
    6: 4,    # S
    7: 2,    # SE
    8: 1,    # E
}

# SAGA Fill Sinks / Flow Direction (0..7 CW from North) -> ESRI D8
SAGA_TO_ESRI_D8 = {
    0: 64,   # N
    1: 128,  # NE
    2: 1,    # E
    3: 2,    # SE
    4: 4,    # S
    5: 8,    # SW
    6: 16,   # W
    7: 32,   # NW
}


def compute_d8_flow_direction(dem: np.ndarray, valid_mask: np.ndarray) -> np.ndarray:
    """
    Computes ESRI D8 flow direction codes (1, 2, 4, 8, 16, 32, 64, 128) via
    vectorized NumPy steepest-descent shifts and resolves flat plateaus with
    multi-source BFS toward spillway cells.
    """
    rows, cols = dem.shape
    fdir = np.zeros((rows, cols), dtype=np.uint8)
    max_slope = np.zeros((rows, cols), dtype=np.float64)

    dem_pad = np.pad(dem, 1, mode="constant", constant_values=np.nan)
    val_pad = np.pad(valid_mask, 1, mode="constant", constant_values=False)
    center_dem = dem_pad[1:-1, 1:-1]
    center_val = val_pad[1:-1, 1:-1]

    for dr, dc, code, dist in D8_OFFSETS:
        n_dem = dem_pad[1 + dr : rows + 1 + dr, 1 + dc : cols + 1 + dc]
        n_val = val_pad[1 + dr : rows + 1 + dr, 1 + dc : cols + 1 + dc]

        edge_spill = center_val & (~n_val) & (fdir == 0)
        fdir = np.where(edge_spill, code, fdir)

        both_val = center_val & n_val
        drop = np.where(both_val, (center_dem - n_dem) / dist, -1.0)
        better = both_val & (drop > max_slope)
        max_slope = np.where(better, drop, max_slope)
        fdir = np.where(better, code, fdir)

    flat_coords = np.argwhere(valid_mask & (fdir == 0))
    if flat_coords.size == 0:
        return fdir

    flat_queue = deque()
    for r, c in flat_coords:
        elev = dem[r, c]
        for dr, dc, code, _ in D8_OFFSETS:
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and valid_mask[nr, nc]:
                if dem[nr, nc] == elev and fdir[nr, nc] != 0:
                    fdir[r, c] = code
                    flat_queue.append((int(r), int(c)))
                    break

    while flat_queue:
        r, c = flat_queue.popleft()
        elev = dem[r, c]
        for dr, dc, _, _ in D8_OFFSETS:
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and valid_mask[nr, nc]:
                if fdir[nr, nc] == 0 and dem[nr, nc] == elev:
                    for b_dr, b_dc, b_code, _ in D8_OFFSETS:
                        if nr + b_dr == r and nc + b_dc == c:
                            fdir[nr, nc] = b_code
                            flat_queue.append((nr, nc))
                            break
    return fdir


def compute_flow_accumulation(fdir: np.ndarray, valid_mask: np.ndarray) -> np.ndarray:
    """Computes O(N) topological wavefront flow accumulation (upslope contributing cells)."""
    rows, cols = fdir.shape
    in_degree = np.zeros((rows, cols), dtype=np.int16)
    acc = np.where(valid_mask, 1, 0).astype(np.int32)

    for dr, dc, code, _ in D8_OFFSETS:
        match = valid_mask & (fdir == code)
        if not np.any(match):
            continue
        r_idx, c_idx = np.nonzero(match)
        nr = r_idx + dr
        nc = c_idx + dc
        in_bounds = (nr >= 0) & (nr < rows) & (nc >= 0) & (nc < cols)
        nr = nr[in_bounds]
        nc = nc[in_bounds]
        v = valid_mask[nr, nc]
        np.add.at(in_degree, (nr[v], nc[v]), 1)

    src_r, src_c = np.nonzero(valid_mask & (in_degree == 0))
    queue = deque(zip(src_r.tolist(), src_c.tolist(), strict=True))

    while queue:
        r, c = queue.popleft()
        code = int(fdir[r, c])
        if code in CODE_TO_DELTA:
            dr, dc = CODE_TO_DELTA[code]
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and valid_mask[nr, nc]:
                acc[nr, nc] += acc[r, c]
                in_degree[nr, nc] -= 1
                if in_degree[nr, nc] == 0:
                    queue.append((nr, nc))
    return acc


def delineate_watershed_mask(
    fdir: np.ndarray, valid_mask: np.ndarray, outlet_r: int, outlet_c: int
) -> np.ndarray:
    """Traces all upslope cells draining into (outlet_r, outlet_c) via reverse D8 BFS."""
    rows, cols = fdir.shape
    ws_mask = np.zeros((rows, cols), dtype=np.uint8)
    if not (0 <= outlet_r < rows and 0 <= outlet_c < cols) or not valid_mask[outlet_r, outlet_c]:
        return ws_mask

    ws_mask[outlet_r, outlet_c] = 1
    queue = deque([(outlet_r, outlet_c)])
    while queue:
        r, c = queue.popleft()
        for dr, dc, _, _ in D8_OFFSETS:
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and valid_mask[nr, nc] and ws_mask[nr, nc] == 0:
                code = int(fdir[nr, nc])
                if code in CODE_TO_DELTA:
                    f_dr, f_dc = CODE_TO_DELTA[code]
                    if nr + f_dr == r and nc + f_dc == c:
                        ws_mask[nr, nc] = 1
                        queue.append((nr, nc))
    return ws_mask


def grass_dir_to_esri_d8(grass_dir: np.ndarray) -> np.ndarray:
    """Maps GRASS r.watershed drainage codes (-8..8 CCW from East) to ESRI D8 (1..128)."""
    esri = np.zeros(grass_dir.shape, dtype=np.uint8)
    abs_dir = np.abs(grass_dir.astype(np.int32))
    for g_code, e_code in GRASS_TO_ESRI_D8.items():
        esri[abs_dir == g_code] = e_code
    return esri


def saga_dir_to_esri_d8(saga_dir: np.ndarray) -> np.ndarray:
    """Maps SAGA flow direction codes (0..7 CW from North) to ESRI D8 (1..128)."""
    esri = np.zeros(saga_dir.shape, dtype=np.uint8)
    s_int = saga_dir.astype(np.int32)
    for s_code, e_code in SAGA_TO_ESRI_D8.items():
        esri[s_int == s_code] = e_code
    return esri


def compute_strahler_order(fdir: np.ndarray, stream_mask: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Computes Strahler stream order via O(N) topological sorting along the D8 stream graph."""
    rows, cols = fdir.shape
    in_degree = np.zeros((rows, cols), dtype=np.int16)
    max_in_order = np.zeros((rows, cols), dtype=np.int16)
    max_in_count = np.zeros((rows, cols), dtype=np.int16)
    order = np.zeros((rows, cols), dtype=np.int16)

    for r in range(rows):
        for c in range(cols):
            if not stream_mask[r, c]:
                continue
            code = int(fdir[r, c])
            if code in CODE_TO_DELTA:
                dr, dc = CODE_TO_DELTA[code]
                nr, nc = r + dr, c + dc
                if 0 <= nr < rows and 0 <= nc < cols and stream_mask[nr, nc]:
                    in_degree[nr, nc] += 1

    orig_in_degree = in_degree.copy()
    queue = deque()
    for r in range(rows):
        for c in range(cols):
            if stream_mask[r, c] and in_degree[r, c] == 0:
                order[r, c] = 1
                queue.append((r, c))

    while queue:
        r, c = queue.popleft()
        cur_ord = int(order[r, c])
        code = int(fdir[r, c])
        if code in CODE_TO_DELTA:
            dr, dc = CODE_TO_DELTA[code]
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and stream_mask[nr, nc]:
                if cur_ord > max_in_order[nr, nc]:
                    max_in_order[nr, nc] = cur_ord
                    max_in_count[nr, nc] = 1
                elif cur_ord == max_in_order[nr, nc]:
                    max_in_count[nr, nc] += 1

                in_degree[nr, nc] -= 1
                if in_degree[nr, nc] == 0:
                    if max_in_count[nr, nc] >= 2:
                        order[nr, nc] = max_in_order[nr, nc] + 1
                    else:
                        order[nr, nc] = max_in_order[nr, nc]
                    queue.append((nr, nc))
    return order, orig_in_degree
