import os
import sys
import shutil
import runpy
import functools
import importlib.abc

DEFAULT_SANDBOX_FONT_DIR = "/usr/share/fonts/truetype/custom"
DEFAULT_SANDBOX_FONT_FAMILY = "SandboxFont"
DEFAULT_PREBUILT_MPL_DIR = "/home/sandboxuser/.matplotlib"
MAX_FILE_SIZE_BYTES = 32 * 1024 * 1024  # 32 MB per file limit

# Lock only font-family resolution keys so users can freely customize font.size,
# font.weight, font.style, font.variant, and font.stretch.
LOCKED_FONT_KEYS = frozenset(
    {
        "font.family",
        "font.sans-serif",
        "font.serif",
        "font.monospace",
        "font.cursive",
        "font.fantasy",
    }
)
LOCKED_RC_KEYS = LOCKED_FONT_KEYS | frozenset({"axes.unicode_minus"})

_BOLD_FONT_TOKENS = ("bold", "heavy", "black", "demi")
_BOLD_FONT_SUFFIXES = ("bd", "-b", "_b", "-700", "_700")


def _is_font_key(key) -> bool:
    return isinstance(key, str) and key in LOCKED_FONT_KEYS


def _is_locked_rc_key(key) -> bool:
    return isinstance(key, str) and key in LOCKED_RC_KEYS


def _get_sandbox_fonts(font_family: str) -> list[str]:
    candidates = [font_family, "DejaVu Sans", "Arial", "Helvetica", "sans-serif"]
    return list(dict.fromkeys(c for c in candidates if c))


def _load_runtime_config() -> dict[str, str]:
    """Capture sandbox font and matplotlib paths at startup before user code runs."""
    font_dir = os.environ.get("SANDBOX_FONT_DIR") or DEFAULT_SANDBOX_FONT_DIR
    font_family = os.environ.get("SANDBOX_FONT_FAMILY") or DEFAULT_SANDBOX_FONT_FAMILY
    font_path = os.environ.get("SANDBOX_FONT_PATH") or os.path.join(
        font_dir, f"{font_family}.ttf"
    )
    font_bold_path = os.environ.get("SANDBOX_FONT_BOLD_PATH") or os.path.join(
        font_dir, f"{font_family}-Bold.ttf"
    )
    prebuilt_mpl_dir = (
        os.environ.pop("_SANDBOX_MPL_PREBUILT_DIR", None)
        or os.environ.get("SANDBOX_MPL_PREBUILT_DIR")
        or DEFAULT_PREBUILT_MPL_DIR
    )
    max_nproc = os.environ.pop("_SANDBOX_RLIMIT_NPROC", "32")
    run_dir = os.getcwd()
    local_mpl_dir = os.environ.get("MPLCONFIGDIR") or os.path.join(
        run_dir, ".matplotlib"
    )
    return {
        "font_dir": font_dir,
        "font_family": font_family,
        "font_path": font_path,
        "font_bold_path": font_bold_path,
        "prebuilt_mpl_dir": prebuilt_mpl_dir,
        "run_dir": run_dir,
        "local_mpl_dir": local_mpl_dir,
        "max_nproc": max_nproc,
    }


def _set_rlimit_clamped(resource_mod, limit_key, soft, hard) -> None:
    _cur_soft, cur_hard = resource_mod.getrlimit(limit_key)
    infinity = resource_mod.RLIM_INFINITY
    if cur_hard != infinity:
        soft = min(soft, cur_hard)
        hard = min(hard, cur_hard)
    resource_mod.setrlimit(limit_key, (soft, hard))


def _apply_resource_limits(timeout_sec: int, memory_limit_mb: int, max_nproc: int = 32) -> None:
    try:
        import resource
    except ImportError:
        return

    try:
        # Disable core dumps
        _set_rlimit_clamped(resource, resource.RLIMIT_CORE, 0, 0)

        # Limit maximum single file size (prevents disk/tmpfs exhaustion bombs)
        _set_rlimit_clamped(resource, resource.RLIMIT_FSIZE, MAX_FILE_SIZE_BYTES, MAX_FILE_SIZE_BYTES)

        # Limit open file descriptors
        _set_rlimit_clamped(resource, resource.RLIMIT_NOFILE, 128, 128)

        # Limit data segment (private writable heap/array allocations) strictly to memory_limit_mb,
        # and allow shared library (.so) read-only mapping headroom in RLIMIT_AS for SciPy/PyMatGen.
        max_data_memory = memory_limit_mb * 1024 * 1024
        shared_lib_headroom = 512 * 1024 * 1024
        _set_rlimit_clamped(resource, resource.RLIMIT_DATA, max_data_memory, max_data_memory)
        _set_rlimit_clamped(resource,
            resource.RLIMIT_AS,
            max_data_memory + shared_lib_headroom,
            max_data_memory + shared_lib_headroom,
        )

        # Limit CPU time
        _set_rlimit_clamped(resource, resource.RLIMIT_CPU, timeout_sec, timeout_sec)
        if hasattr(resource, "RLIMIT_NPROC"):
            _set_rlimit_clamped(resource, resource.RLIMIT_NPROC, max_nproc, max_nproc)
    except Exception as e:
        print(f"Sandbox security error: Failed to set resource limits: {e}", file=sys.stderr)
        sys.exit(126)


def _prepare_isolated_mpl_config(config: dict[str, str]) -> None:
    """Ensure prebuilt matplotlib config and font cache exist in the isolated run directory."""
    local_mpl_dir = config["local_mpl_dir"]
    os.environ["MPLCONFIGDIR"] = local_mpl_dir
    try:
        os.makedirs(local_mpl_dir, mode=0o700, exist_ok=True)
        prebuilt_dir = config["prebuilt_mpl_dir"]
        if os.path.isdir(prebuilt_dir):
            for entry in os.scandir(prebuilt_dir):
                if entry.is_file():
                    dst = os.path.join(local_mpl_dir, entry.name)
                    if not os.path.exists(dst):
                        shutil.copyfile(entry.path, dst)
    except Exception as e:
        print(f"Warning: Failed to prepare isolated matplotlib config: {e}", file=sys.stderr)


def _patch_matplotlib_module(matplotlib, config: dict[str, str]) -> None:
    try:
        sandbox_fonts = _get_sandbox_fonts(config["font_family"])
        RcParams = matplotlib.RcParams

        orig_setitem = RcParams.__setitem__
        orig_getitem = RcParams.__getitem__
        orig_get = RcParams.get
        orig_update = RcParams.update
        orig_setdefault = RcParams.setdefault
        orig_pop = RcParams.pop
        orig_ior = getattr(RcParams, "__ior__", None)

        def apply_locked_defaults(target) -> None:
            setter = (
                orig_setitem
                if isinstance(target, RcParams)
                else type(target).__setitem__
            )
            setter(target, "font.family", "sans-serif")
            setter(target, "font.sans-serif", list(sandbox_fonts))
            setter(target, "axes.unicode_minus", False)

        apply_locked_defaults(matplotlib.rcParams)
        if hasattr(matplotlib, "rcParamsDefault"):
            apply_locked_defaults(matplotlib.rcParamsDefault)
        if hasattr(matplotlib, "rcParamsOrig"):
            apply_locked_defaults(matplotlib.rcParamsOrig)

        def patched_setitem(self, key, val):
            if _is_locked_rc_key(key):
                return
            orig_setitem(self, key, val)

        def patched_getitem(self, key):
            val = orig_getitem(self, key)
            if key in LOCKED_FONT_KEYS and isinstance(val, list):
                return list(val)
            return val

        def patched_get(self, key, default=None):
            val = orig_get(self, key, default)
            if key in LOCKED_FONT_KEYS and isinstance(val, list):
                return list(val)
            return val

        def patched_update(self, *args, **kwargs):
            new_args = []
            if args:
                arg = args[0]
                if hasattr(arg, "keys"):
                    filtered_arg = {
                        k: v for k, v in arg.items() if not _is_locked_rc_key(k)
                    }
                else:
                    filtered_arg = [
                        (k, v) for k, v in arg if not _is_locked_rc_key(k)
                    ]
                new_args.append(filtered_arg)
                new_args.extend(args[1:])
            new_kwargs = {
                k: v for k, v in kwargs.items() if not _is_locked_rc_key(k)
            }
            orig_update(self, *new_args, **new_kwargs)

        def patched_setdefault(self, key, default=None):
            if _is_locked_rc_key(key):
                return self.get(key)
            return orig_setdefault(self, key, default)

        def patched_pop(self, key, *args):
            if _is_locked_rc_key(key):
                return self.get(key)
            return orig_pop(self, key, *args)

        def patched_ior(self, other):
            patched_update(self, other)
            return self

        RcParams.__setitem__ = patched_setitem
        RcParams.__getitem__ = patched_getitem
        RcParams.get = patched_get
        RcParams.update = patched_update
        RcParams.setdefault = patched_setdefault
        RcParams.pop = patched_pop
        if orig_ior is not None:
            RcParams.__ior__ = patched_ior

        def restore_our_fonts() -> None:
            apply_locked_defaults(matplotlib.rcParams)
            if hasattr(matplotlib, "rcParamsDefault"):
                apply_locked_defaults(matplotlib.rcParamsDefault)
            if hasattr(matplotlib, "rcParamsOrig"):
                apply_locked_defaults(matplotlib.rcParamsOrig)

        orig_rcdefaults = matplotlib.rcdefaults

        def patched_rcdefaults():
            orig_rcdefaults()
            restore_our_fonts()

        matplotlib.rcdefaults = patched_rcdefaults

        if hasattr(matplotlib, "rc_file_defaults"):
            orig_rc_file_defaults = matplotlib.rc_file_defaults

            def patched_rc_file_defaults():
                orig_rc_file_defaults()
                restore_our_fonts()

            matplotlib.rc_file_defaults = patched_rc_file_defaults
    except Exception as e:
        print(f"Warning: Failed to override matplotlib rcParams: {e}", file=sys.stderr)


def _is_trusted_sandbox_font_file(fname, config: dict[str, str]) -> bool:
    if not fname or not isinstance(fname, (str, bytes, os.PathLike)):
        return False
    try:
        path_str = os.fsdecode(os.fspath(fname))
        real_target = os.path.realpath(path_str)
        if not os.path.isfile(real_target):
            return False
        trusted_files = {
            os.path.realpath(p)
            for p in (config.get("font_path"), config.get("font_bold_path"))
            if p
        }
        if real_target in trusted_files:
            return True
        font_dir = config.get("font_dir")
        if font_dir:
            real_dir = os.path.realpath(font_dir)
            return os.path.commonpath([real_dir, real_target]) == real_dir
    except (TypeError, ValueError, OSError):
        return False
    return False


def _patch_font_manager_module(font_manager, config: dict[str, str]) -> None:
    try:
        FontProperties = font_manager.FontProperties
        orig_fp_init = FontProperties.__init__
        orig_set_family = getattr(FontProperties, "set_family", None)
        orig_set_fname = getattr(FontProperties, "set_fname", None)
        orig_set_file = getattr(FontProperties, "set_file", None)

        def patched_fp_init(self, *args, **kwargs):
            orig_fp_init(self, *args, **kwargs)
            if orig_set_family:
                orig_set_family(self, "sans-serif")
            current_fname = (
                self.get_fname()
                if hasattr(self, "get_fname")
                else getattr(self, "_file", None)
            )
            if not _is_trusted_sandbox_font_file(current_fname, config):
                if orig_set_fname:
                    orig_set_fname(self, None)
                elif orig_set_file:
                    orig_set_file(self, None)

        FontProperties.__init__ = patched_fp_init

        if orig_set_family:
            FontProperties.set_family = lambda self, family: orig_set_family(
                self, "sans-serif"
            )

        if hasattr(FontProperties, "set_fontname"):
            orig_set_fontname = FontProperties.set_fontname
            FontProperties.set_fontname = lambda self, family: orig_set_fontname(
                self, "sans-serif"
            )

        if hasattr(FontProperties, "set_name"):
            orig_set_name = FontProperties.set_name
            FontProperties.set_name = lambda self, family: orig_set_name(
                self, "sans-serif"
            )

        if orig_set_fname:
            FontProperties.set_fname = lambda self, fname: orig_set_fname(
                self, fname if _is_trusted_sandbox_font_file(fname, config) else None
            )

        if orig_set_file:
            FontProperties.set_file = lambda self, fname: orig_set_file(
                self, fname if _is_trusted_sandbox_font_file(fname, config) else None
            )
    except Exception as e:
        print(
            f"Warning: Failed to override matplotlib FontProperties: {e}",
            file=sys.stderr,
        )


def _patch_figure_module(figure_mod, _config: dict[str, str] | None = None) -> None:
    try:
        Figure = figure_mod.Figure
        orig_savefig = Figure.savefig

        def patched_savefig(self, *args, **kwargs):
            fname = args[0] if args else kwargs.get("fname")
            if isinstance(fname, (str, bytes, os.PathLike)):
                self._sandbox_saved = True
            return orig_savefig(self, *args, **kwargs)

        Figure.savefig = patched_savefig
    except Exception:
        pass


def _looks_like_bold_font(font_arg) -> bool:
    if not isinstance(font_arg, (str, bytes, os.PathLike)):
        return False
    try:
        path_str = os.fsdecode(os.fspath(font_arg))
    except (TypeError, ValueError):
        return False
    stem = os.path.splitext(os.path.basename(path_str))[0].lower()
    return any(tok in stem for tok in _BOLD_FONT_TOKENS) or stem.endswith(
        _BOLD_FONT_SUFFIXES
    )


def _resolve_pil_fallback_font(font_arg, config: dict[str, str]) -> str | None:
    regular_path = config.get("font_path")
    bold_path = config.get("font_bold_path")
    candidates = (
        (bold_path, regular_path)
        if _looks_like_bold_font(font_arg)
        else (regular_path, bold_path)
    )
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _patch_pil_imagefont_module(imagefont_mod, config: dict[str, str]) -> None:
    try:
        orig_truetype = imagefont_mod.truetype

        @functools.wraps(orig_truetype)
        def patched_truetype(*args, **kwargs):
            try:
                return orig_truetype(*args, **kwargs)
            except OSError:
                font_arg = args[0] if args else kwargs.get("font")
                if font_arg is not None and not isinstance(
                    font_arg, (str, bytes, os.PathLike)
                ):
                    raise
                fallback_path = _resolve_pil_fallback_font(font_arg, config)
                if not fallback_path:
                    raise
                same_path = False
                if font_arg is not None:
                    try:
                        same_path = os.path.realpath(
                            os.fsdecode(os.fspath(font_arg))
                        ) == os.path.realpath(fallback_path)
                    except (TypeError, ValueError, OSError):
                        same_path = False
                if same_path:
                    raise
                new_args = list(args)
                new_kwargs = dict(kwargs)
                if new_args:
                    new_args[0] = fallback_path
                else:
                    new_kwargs["font"] = fallback_path
                if len(new_args) >= 3:
                    new_args[2] = 0
                if "index" in new_kwargs:
                    new_kwargs["index"] = 0
                return orig_truetype(*new_args, **new_kwargs)

        imagefont_mod.truetype = patched_truetype
    except Exception as e:
        print(
            f"Warning: Failed to patch PIL.ImageFont.truetype: {e}",
            file=sys.stderr,
        )


class _LazySandboxPatchFinder(importlib.abc.MetaPathFinder):
    """Intercepts matplotlib and PIL.ImageFont imports lazily with zero overhead for non-plotting code."""

    _TARGET_HOOKS = {
        "matplotlib": _patch_matplotlib_module,
        "matplotlib.font_manager": _patch_font_manager_module,
        "matplotlib.figure": _patch_figure_module,
        "PIL.ImageFont": _patch_pil_imagefont_module,
    }

    def __init__(self, config: dict[str, str]) -> None:
        self._config = config
        self._in_find_spec = False
        self._intercepted: set[str] = set()

    def find_spec(self, fullname: str, path, target=None):
        if (
            self._in_find_spec
            or fullname not in self._TARGET_HOOKS
            or fullname in self._intercepted
        ):
            return None

        if fullname == "matplotlib":
            _prepare_isolated_mpl_config(self._config)

        self._in_find_spec = True
        try:
            spec = None
            for finder in sys.meta_path:
                if finder is self:
                    continue
                if hasattr(finder, "find_spec"):
                    spec = finder.find_spec(fullname, path, target)
                    if spec is not None:
                        break
        finally:
            self._in_find_spec = False

        if (
            spec is None
            or spec.loader is None
            or not hasattr(spec.loader, "exec_module")
        ):
            return None

        self._intercepted.add(fullname)
        callback = self._TARGET_HOOKS[fullname]
        orig_exec_module = spec.loader.exec_module

        def _wrapped_exec_module(module):
            orig_exec_module(module)
            callback(module, self._config)
            if (
                len(self._intercepted) >= len(self._TARGET_HOOKS)
                and self in sys.meta_path
            ):
                sys.meta_path.remove(self)

        spec.loader.exec_module = _wrapped_exec_module
        return spec


def _auto_save_unsaved_figures() -> None:
    if "matplotlib.pyplot" not in sys.modules:
        return
    try:
        import matplotlib.pyplot as plt

        fignums = plt.get_fignums()
        auto_idx = 1
        for fignum in fignums:
            fig = plt.figure(fignum)
            if getattr(fig, "_sandbox_saved", False):
                continue

            while True:
                filename = "plot.png" if auto_idx == 1 else f"plot_{auto_idx}.png"
                auto_idx += 1
                if not os.path.exists(filename):
                    break

            fig.savefig(filename, dpi=200, bbox_inches="tight")
    except Exception as e:
        print(f"Warning: Failed to auto-save matplotlib figure: {e}", file=sys.stderr)


def main() -> None:
    if len(sys.argv) < 4:
        print(
            "Usage: runner.py <code_file_path> <timeout_sec> <memory_limit_mb>",
            file=sys.stderr,
        )
        sys.exit(2)

    code_file_path = sys.argv[1]
    timeout_sec = int(sys.argv[2])
    memory_limit_mb = int(sys.argv[3])

    config = _load_runtime_config()

    # Present clean sys.argv and sys.path (removing /app and pointing to run_dir) to user code
    run_dir = config["run_dir"]
    app_dir = os.path.dirname(os.path.abspath(__file__))
    sys.argv = [code_file_path]
    sys.path[:] = [
        p for p in sys.path if p and os.path.abspath(p) != app_dir
    ]
    sys.path.insert(0, run_dir)

    _apply_resource_limits(timeout_sec, memory_limit_mb, int(config["max_nproc"]))
    sys.meta_path.insert(0, _LazySandboxPatchFinder(config))

    try:
        runpy.run_path(code_file_path, run_name="__main__")
        _auto_save_unsaved_figures()
    except SystemExit as e:
        sys.exit(e.code)
    except MemoryError:
        import traceback

        traceback.print_exc()
        sys.exit(125)
    except Exception:
        import traceback

        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
