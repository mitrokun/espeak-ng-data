"""Гибридный бэкенд Piper: ORT CPU + статические тайлы на OpenVINO (flow+dec на GPU, dec на NPU)."""

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

_LOGGER = logging.getLogger(__name__)

try:
    import onnxruntime as ort
    ORT_AVAILABLE = True
except ImportError:
    ort = None
    ORT_AVAILABLE = False

try:
    import onnx
    from onnx import TensorProto, helper, utils as onnx_utils
    import openvino as ov
    OV_AVAILABLE = True
except ImportError:
    onnx = None
    TensorProto = None
    helper = None
    onnx_utils = None
    ov = None
    OV_AVAILABLE = False


def _make_ort_options(no_spin: bool = False) -> Any:
    opts = ort.SessionOptions()
    if no_spin:
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return opts


def _is_flow_node(name: str) -> bool:
    return name.lower().lstrip("/").startswith("flow")


def _get_tensor_elem_type(tensor_name: str, producers: Dict[str, Any]) -> int:
    node = producers.get(tensor_name)
    if node is not None and node.op_type == "Cast":
        for attr in node.attribute:
            if attr.name == "to":
                return int(attr.i)
    return int(TensorProto.FLOAT)


def _find_dec_cut_tensor(model: Any) -> Tuple[str, int]:
    """Ищет границу прямо перед /dec/conv_pre и число входных каналов."""
    inits = {i.name: i for i in model.graph.initializer}
    conv_pre_nodes = [
        n
        for n in model.graph.node
        if n.op_type == "Conv" and "conv_pre" in n.name.lower()
    ]
    if len(conv_pre_nodes) != 1:
        raise RuntimeError(
            f"Expected exactly 1 conv_pre Conv node, found {len(conv_pre_nodes)}"
        )

    node = conv_pre_nodes[0]
    dyn_inputs = [inp for inp in node.input if inp and inp not in inits]
    if len(dyn_inputs) != 1:
        raise RuntimeError(
            f"Expected 1 dynamic input for {node.name}, found {dyn_inputs}"
        )

    cut_tensor = dyn_inputs[0]
    channels = 192
    for inp in node.input:
        if inp in inits and len(inits[inp].dims) == 3:
            channels = int(inits[inp].dims[1])
            break

    return cut_tensor, channels


def _find_flow_cut_tensors(model: Any) -> List[str]:
    """
    Находит внешние динамические входы в подграф flow (обычно z_p и y_mask),
    отсеивая константы и внутренние ветки активаций (tanh*sigmoid), которые
    зависят от узлов самого flow.
    """
    g = model.graph
    inits = {i.name for i in g.initializer}
    producers = {out: n for n in g.node for out in n.output}
    flow_nodes = [n for n in g.node if _is_flow_node(n.name)]
    if not flow_nodes:
        raise RuntimeError("No 'flow' nodes found in model")

    flow_node_names = {n.name for n in flow_nodes}
    flow_outputs = {out for n in flow_nodes for out in n.output}
    memo: Dict[str, bool] = {}

    def depends_on_flow(tensor_name: str, visiting: Optional[set] = None) -> bool:
        if tensor_name in memo:
            return memo[tensor_name]
        prod = producers.get(tensor_name)
        if prod is None:
            memo[tensor_name] = False
            return False
        if prod.name in flow_node_names:
            memo[tensor_name] = True
            return True

        if visiting is None:
            visiting = set()
        if tensor_name in visiting:
            return False
        visiting.add(tensor_name)

        res = any(
            depends_on_flow(inp, visiting)
            for inp in prod.input
            if inp and inp not in inits
        )
        visiting.remove(tensor_name)
        memo[tensor_name] = res
        return res

    candidates: List[str] = []
    seen = set()
    for n in flow_nodes:
        for inp in n.input:
            if not inp or inp in inits or inp in flow_outputs or inp in seen:
                continue
            seen.add(inp)
            prod = producers.get(inp)
            if prod is not None and prod.op_type == "Constant":
                continue
            if depends_on_flow(inp):
                continue
            candidates.append(inp)

    if len(candidates) != 2:
        raise RuntimeError(
            f"Expected 2 external inputs into flow (z_p, y_mask), found {candidates}"
        )
    return candidates


def prepare_dec_split(model_path: Path) -> Tuple[Path, Path, Path, Dict[str, Any]]:
    """Разрезает Piper .onnx перед /dec/conv_pre -> encoder.onnx + decoder.onnx."""
    out_dir = model_path.parent / f"split_{model_path.stem}"
    out_dir.mkdir(parents=True, exist_ok=True)

    enc_path = out_dir / "encoder.onnx"
    dec_path = out_dir / "decoder.onnx"
    meta_path = out_dir / "meta.json"
    st = model_path.stat()

    if meta_path.exists() and enc_path.exists() and dec_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (
                meta.get("stage", "dec") == "dec"
                and meta.get("size") == st.st_size
                and meta.get("mtime_ns") == st.st_mtime_ns
            ):
                return out_dir, enc_path, dec_path, meta
        except Exception:
            pass

    _LOGGER.info(f"Splitting '{model_path.name}' (dec) into encoder.onnx + decoder.onnx...")
    t0 = time.perf_counter()

    raw_model = onnx.load(str(model_path))
    in_names = [i.name for i in raw_model.graph.input]
    out_name = raw_model.graph.output[0].name
    cut_tensor, channels = _find_dec_cut_tensor(raw_model)

    existing_vi = {vi.name for vi in raw_model.graph.value_info}
    tmp_path = out_dir / "_annotated.onnx"
    if cut_tensor not in existing_vi:
        raw_model.graph.value_info.append(
            helper.make_tensor_value_info(
                cut_tensor, TensorProto.FLOAT, [1, channels, None]
            )
        )
        onnx.save(raw_model, str(tmp_path))
        src_for_extract = tmp_path
    else:
        src_for_extract = model_path

    try:
        onnx_utils.extract_model(
            str(src_for_extract), str(enc_path), in_names, [cut_tensor]
        )
        onnx_utils.extract_model(
            str(src_for_extract), str(dec_path), [cut_tensor], [out_name]
        )
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    dec_m = onnx.load(str(dec_path))
    dec_inputs = [i.name for i in dec_m.graph.input]
    if dec_inputs != [cut_tensor]:
        raise RuntimeError(
            f"Decoder has unexpected inputs: {dec_inputs} (expected [{cut_tensor}])"
        )

    meta = {
        "stage": "dec",
        "cut_tensor": cut_tensor,
        "channels": channels,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "decoder_nodes": len(dec_m.graph.node),
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    _LOGGER.info(
        f"Split (dec) done in {time.perf_counter() - t0:.2f}s "
        f"(cut={cut_tensor}, ch={channels}, dec_nodes={meta['decoder_nodes']})"
    )
    return out_dir, enc_path, dec_path, meta


def prepare_flow_dec_split(model_path: Path) -> Tuple[Path, Path, Path, Dict[str, Any]]:
    """Разрезает Piper .onnx перед flow -> frontend.onnx + flow_dec.onnx."""
    out_dir = model_path.parent / f"split_flowdec_{model_path.stem}"
    out_dir.mkdir(parents=True, exist_ok=True)

    fe_path = out_dir / "frontend.onnx"
    fd_path = out_dir / "flow_dec.onnx"
    meta_path = out_dir / "meta.json"
    st = model_path.stat()

    if meta_path.exists() and fe_path.exists() and fd_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (
                meta.get("stage") == "flow_dec"
                and meta.get("size") == st.st_size
                and meta.get("mtime_ns") == st.st_mtime_ns
            ):
                return out_dir, fe_path, fd_path, meta
        except Exception:
            pass

    _LOGGER.info(
        f"Splitting '{model_path.name}' (flow+dec) into frontend.onnx + flow_dec.onnx..."
    )
    t0 = time.perf_counter()

    raw_model = onnx.load(str(model_path))
    in_names = [i.name for i in raw_model.graph.input]
    out_name = raw_model.graph.output[0].name
    producers = {out: n for n in raw_model.graph.node for out in n.output}

    cut_tensors = _find_flow_cut_tensors(raw_model)
    existing_vi = {vi.name for vi in raw_model.graph.value_info}
    need_save = False
    for ct in cut_tensors:
        if ct not in existing_vi:
            elem_type = _get_tensor_elem_type(ct, producers)
            raw_model.graph.value_info.append(
                helper.make_tensor_value_info(ct, elem_type, None)
            )
            need_save = True

    tmp_path = out_dir / "_annotated.onnx"
    if need_save:
        onnx.save(raw_model, str(tmp_path))
        src_for_extract = tmp_path
    else:
        src_for_extract = model_path

    try:
        onnx_utils.extract_model(
            str(src_for_extract), str(fe_path), in_names, cut_tensors
        )
        onnx_utils.extract_model(
            str(src_for_extract), str(fd_path), cut_tensors, [out_name]
        )
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    fd_m = onnx.load(str(fd_path))
    fd_inputs = [i.name for i in fd_m.graph.input]
    if set(fd_inputs) != set(cut_tensors) or len(fd_inputs) != 2:
        raise RuntimeError(
            f"flow_dec has unexpected inputs: {fd_inputs} (expected {cut_tensors})"
        )

    # Один короткий пробный прогон frontend, чтобы точно определить z_p [1, C, T] и y_mask [1, 1, T]
    probe_sess = ort.InferenceSession(
        str(fe_path), sess_options=_make_ort_options(True), providers=["CPUExecutionProvider"]
    )
    probe_in_names = [i.name for i in probe_sess.get_inputs()]
    probe_feed: Dict[str, Any] = {
        "input": np.zeros((1, 10), dtype=np.int64),
        "input_lengths": np.array([10], dtype=np.int64),
        "scales": np.array([0.667, 1.0, 0.8], dtype=np.float32),
    }
    if "sid" in probe_in_names:
        probe_feed["sid"] = np.array([0], dtype=np.int64)

    probe_outs = probe_sess.run(cut_tensors, probe_feed)
    del probe_sess

    z_tensor = None
    mask_tensor = None
    channels = 0
    z_dtype = "float32"
    mask_dtype = "float32"

    for name, arr in zip(cut_tensors, probe_outs):
        if arr.ndim != 3:
            raise RuntimeError(f"Expected 3D tensor for {name}, got shape {arr.shape}")
        if arr.shape[1] == 1:
            mask_tensor = name
            mask_dtype = str(arr.dtype)
        else:
            z_tensor = name
            channels = int(arr.shape[1])
            z_dtype = str(arr.dtype)

    if not z_tensor or not mask_tensor or channels <= 1:
        raise RuntimeError(
            f"Could not classify flow inputs: {[(n, a.shape) for n, a in zip(cut_tensors, probe_outs)]}"
        )

    meta = {
        "stage": "flow_dec",
        "z_tensor": z_tensor,
        "mask_tensor": mask_tensor,
        "channels": channels,
        "z_dtype": z_dtype,
        "mask_dtype": mask_dtype,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "flow_dec_nodes": len(fd_m.graph.node),
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    _LOGGER.info(
        f"Split (flow+dec) done in {time.perf_counter() - t0:.2f}s "
        f"(z={z_tensor}[ch={channels}], mask={mask_tensor}, nodes={meta['flow_dec_nodes']})"
    )
    return out_dir, fe_path, fd_path, meta


class HybridPiperSession:
    """
    Прокси-сессия для PiperVoice.session:
    - stage='dec':      encoder (ORT CPU)  + static decoder   (OpenVINO)
    - stage='flow_dec': frontend (ORT CPU) + static flow+dec  (OpenVINO)
    """

    def __init__(
        self,
        enc_sess: Any,
        compiled_tail: Any,
        stage: str,
        meta: Dict[str, Any],
        tile_frames: int,
        overlap_frames: int,
    ) -> None:
        if tile_frames <= 2 * overlap_frames:
            raise ValueError(
                f"tile_frames ({tile_frames}) must be > 2 * overlap_frames ({overlap_frames})"
            )

        self._enc_sess = enc_sess
        self._req = compiled_tail.create_infer_request()
        self._out_port = compiled_tail.output(0)
        self._stage = stage
        self._channels = int(meta["channels"])
        self._tile_frames = tile_frames
        self._overlap = overlap_frames
        self._core = tile_frames - 2 * overlap_frames

        if stage == "flow_dec":
            self._z_tensor = meta["z_tensor"]
            self._mask_tensor = meta["mask_tensor"]
            self._z_dtype = np.dtype(meta.get("z_dtype", "float32"))
            self._mask_dtype = np.dtype(meta.get("mask_dtype", "float32"))
            dummy_feed = {
                self._z_tensor: np.zeros((1, self._channels, tile_frames), dtype=self._z_dtype),
                self._mask_tensor: np.zeros((1, 1, tile_frames), dtype=self._mask_dtype),
            }
        else:
            self._cut_tensor = meta["cut_tensor"]
            self._z_dtype = np.float32
            dummy_feed = {
                self._cut_tensor: np.zeros((1, self._channels, tile_frames), dtype=np.float32),
            }

        # Определяем hop_length и исходную форму выхода одним тестовым тайлом
        self._req.infer(dummy_feed)
        dummy_out = self._req.get_tensor(self._out_port).data
        self._out_prefix = tuple(dummy_out.shape[:-1])
        total_samples = int(dummy_out.shape[-1])
        if total_samples <= 0 or total_samples % tile_frames != 0:
            raise RuntimeError(
                f"Unexpected tail output shape {tuple(dummy_out.shape)} "
                f"for tile_frames={tile_frames}"
            )
        self._hop = total_samples // tile_frames

    def _decode_dec_tiled(self, z: np.ndarray) -> np.ndarray:
        _, c, total_t = z.shape
        if total_t <= 0:
            return np.zeros((0,), dtype=np.float32)

        tile = np.zeros((1, c, self._tile_frames), dtype=z.dtype)
        chunks: List[np.ndarray] = []
        start = 0

        while start < total_t:
            valid_frames = min(self._core, total_t - start)
            s0 = max(0, start - self._overlap)
            s1 = min(total_t, start + self._core + self._overlap)
            left_pad = max(0, self._overlap - start)

            tile.fill(0)
            tile[:, :, left_pad : left_pad + (s1 - s0)] = z[:, :, s0:s1]

            self._req.infer({self._cut_tensor: tile})
            wav_tile = self._req.get_tensor(self._out_port).data.copy().reshape(-1)
            chunks.append(
                wav_tile[
                    self._overlap * self._hop : (self._overlap + valid_frames) * self._hop
                ]
            )
            start += self._core

        return np.concatenate(chunks, axis=0)

    def _decode_flowdec_tiled(self, z_p: np.ndarray, y_mask: np.ndarray) -> np.ndarray:
        _, c, total_t = z_p.shape
        if total_t <= 0:
            return np.zeros((0,), dtype=np.float32)

        tile_z = np.zeros((1, c, self._tile_frames), dtype=z_p.dtype)
        tile_m = np.zeros((1, 1, self._tile_frames), dtype=y_mask.dtype)
        chunks: List[np.ndarray] = []
        start = 0

        while start < total_t:
            valid_frames = min(self._core, total_t - start)
            s0 = max(0, start - self._overlap)
            s1 = min(total_t, start + self._core + self._overlap)
            left_pad = max(0, self._overlap - start)

            tile_z.fill(0)
            tile_m.fill(0)
            tile_z[:, :, left_pad : left_pad + (s1 - s0)] = z_p[:, :, s0:s1]
            tile_m[:, :, left_pad : left_pad + (s1 - s0)] = y_mask[:, :, s0:s1]

            self._req.infer({self._z_tensor: tile_z, self._mask_tensor: tile_m})
            wav_tile = self._req.get_tensor(self._out_port).data.copy().reshape(-1)
            chunks.append(
                wav_tile[
                    self._overlap * self._hop : (self._overlap + valid_frames) * self._hop
                ]
            )
            start += self._core

        return np.concatenate(chunks, axis=0)

    def run(self, output_names: Any, input_feed: Dict[str, Any], run_options: Any = None):
        if self._stage == "flow_dec":
            z_p, y_mask = self._enc_sess.run(
                [self._z_tensor, self._mask_tensor], input_feed
            )
            wav = self._decode_flowdec_tiled(z_p, y_mask)
        else:
            z = self._enc_sess.run(None, input_feed)[0]
            wav = self._decode_dec_tiled(z)
        return [wav.reshape(*self._out_prefix, -1).astype(np.float32, copy=False)]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._enc_sess, name)


def apply_ort_no_spin(voice: Any, model_path: Path) -> None:
    """Пересоздаёт CPU-сессию ORT без спин-ожидания потоков."""
    if not ORT_AVAILABLE:
        return
    opts = _make_ort_options(no_spin=True)
    voice.session = ort.InferenceSession(
        str(model_path), sess_options=opts, providers=["CPUExecutionProvider"]
    )
    _LOGGER.debug(f"ORT allow_spinning=0 enabled for '{model_path.stem}'")


def _attach_stage(
    voice: Any,
    core: Any,
    model_path: Path,
    device: str,
    stage: str,
    tile_frames: Optional[int],
    overlap_frames: Optional[int],
    no_spin: bool,
) -> None:
    if stage == "flow_dec":
        tile = 512 if tile_frames is None else tile_frames
        overlap = 64 if overlap_frames is None else overlap_frames
        out_dir, enc_path, tail_path, meta = prepare_flow_dec_split(model_path)
        reshape_map = {
            meta["z_tensor"]: ov.PartialShape([1, int(meta["channels"]), tile]),
            meta["mask_tensor"]: ov.PartialShape([1, 1, tile]),
        }
        cache_sub = f"{device.lower()}_def_{tile}"
    else:
        tile = 256 if tile_frames is None else tile_frames
        overlap = 32 if overlap_frames is None else overlap_frames
        out_dir, enc_path, tail_path, meta = prepare_dec_split(model_path)
        reshape_map = {
            meta["cut_tensor"]: ov.PartialShape([1, int(meta["channels"]), tile]),
        }
        if device == "NPU":
            cache_sub = "npu" if tile == 256 else f"npu_{tile}"
        else:
            cache_sub = "gpu_def" if tile == 256 else f"gpu_def_{tile}"

    cache_dir = out_dir / "ov_cache" / cache_sub
    cache_dir.mkdir(parents=True, exist_ok=True)

    _LOGGER.info(
        f"Loading OpenVINO {device} ({stage}) for '{model_path.stem}' "
        f"(tile={tile}, overlap={overlap})..."
    )
    t0 = time.perf_counter()
    ov_tail_model = core.read_model(str(tail_path))
    ov_tail_model.reshape(reshape_map)
    compiled_tail = core.compile_model(
        ov_tail_model, device, config={"CACHE_DIR": str(cache_dir)}
    )
    _LOGGER.info(
        f"OpenVINO {device} ({stage}) ready in {time.perf_counter() - t0:.2f}s"
    )

    opts = _make_ort_options(no_spin=no_spin)
    enc_sess = ort.InferenceSession(
        str(enc_path), sess_options=opts, providers=["CPUExecutionProvider"]
    )

    voice.session = HybridPiperSession(
        enc_sess=enc_sess,
        compiled_tail=compiled_tail,
        stage=stage,
        meta=meta,
        tile_frames=tile,
        overlap_frames=overlap,
    )


def attach_hybrid_decoder(
    voice: Any,
    model_path: Path,
    backend: str = "npu",
    tile_frames: Optional[int] = None,
    overlap_frames: Optional[int] = None,
    no_spin: bool = False,
) -> None:
    """
    Подключает гибридный бэкенд к PiperVoice:
    - GPU: пробует flow+dec (512/64 по умолчанию), при ошибке откатывается на dec (256/32)
    - NPU: использует dec (256/32 по умолчанию)
    """
    if not (OV_AVAILABLE and ORT_AVAILABLE):
        raise RuntimeError("Install `openvino` and `onnx` to use NPU/GPU backend")

    device = backend.upper()
    core = ov.Core()
    if device not in core.available_devices:
        raise RuntimeError(
            f"OpenVINO device '{device}' not found in {core.available_devices}"
        )

    if device == "GPU":
        try:
            _attach_stage(
                voice, core, model_path, device, "flow_dec",
                tile_frames, overlap_frames, no_spin,
            )
            return
        except Exception as e:
            _LOGGER.warning(
                f"GPU flow+dec split failed for '{model_path.stem}' ({e}). "
                "Falling back to dec-only split."
            )

    _attach_stage(
        voice, core, model_path, device, "dec",
        tile_frames, overlap_frames, no_spin,
    )