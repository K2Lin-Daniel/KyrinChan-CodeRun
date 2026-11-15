import os
import sys
import shutil
import runpy
import importlib.abc

SANDBOX_FONTS = ["SandboxFont", "DejaVu Sans", "Arial", "Helvetica", "sans-serif"]
PREBUILT_MPL_DIR = "/home/sandboxuser/.matplotlib"
MAX_FILE_SIZE_BYTES = 32 * 1024 * 1024  # 32 MB per file limit


def _apply_resource_limits(timeout_sec: int, memory_limit_mb: int) -> None:
    try:
        import resource
    except ImportError:
        return

    try:
        # Disable core dumps
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        # Limit maximum single file size (prevents disk/tmpfs exhaustion bombs)
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_SIZE_BYTES, MAX_FILE_SIZE_BYTES))

        # Limit open file descriptors
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))

        # Limit data segment (private writable heap/array allocations) strictly to memory_limit_mb,
        # and allow shared library (.so) read-only mapping headroom in RLIMIT_AS for SciPy/PyMatGen.
        max_data_memory = memory_limit_mb * 1024 * 1024
        shared_lib_headroom = 512 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_DATA, (max_data_memory, max_data_memory))
        resource.setrlimit(
            resource.RLIMIT_AS,
            (max_data_memory + shared_lib_headroom, max_data_memory + shared_lib_headroom),
        )

        # Limit CPU time
        resource.setrlimit(resource.RLIMIT_CPU, (timeout_sec, timeout_sec))
    except Exception as e:
        print(f"Warning: Failed to set resource limits: {e}", file=sys.stderr)


def _prepare_isolated_mpl_config() -> None:
    """Copy prebuilt matplotlib font cache into an isolated per-run directory on demand."""
    local_mpl_dir = os.path.join(os.getcwd(), ".matplotlib")
    os.environ["MPLCONFIGDIR"] = local_mpl_dir
    if os.path.exists(local_mpl_dir):
        return
    try:
        if os.path.isdir(PREBUILT_MPL_DIR):
            shutil.copytree(PREBUILT_MPL_DIR, local_mpl_dir, copy_function=shutil.copy)
        else:
            os.makedirs(local_mpl_dir, exist_ok=True)
    except Exception:
        pass


def _patch_matplotlib_module(matplotlib) -> None:
    try:
        matplotlib.rcParams["font.family"] = "sans-serif"
        matplotlib.rcParams["font.sans-serif"] = list(SANDBOX_FONTS)
        matplotlib.rcParams["axes.unicode_minus"] = False

        if hasattr(matplotlib, "rcParamsDefault"):
            matplotlib.rcParamsDefault["font.family"] = "sans-serif"
            matplotlib.rcParamsDefault["font.sans-serif"] = list(SANDBOX_FONTS)
            matplotlib.rcParamsDefault["axes.unicode_minus"] = False

        orig_setitem = matplotlib.RcParams.__setitem__
        orig_update = matplotlib.RcParams.update
        orig_setdefault = matplotlib.RcParams.setdefault
        orig_pop = matplotlib.RcParams.pop

        def _is_font_key(key) -> bool:
            return isinstance(key, str) and (key.startswith("font.") or key == "font")

        def patched_setitem(self, key, val):
            if _is_font_key(key):
                return
            orig_setitem(self, key, val)

        def patched_update(self, *args, **kwargs):
            new_args = []
            if args:
                arg = args[0]
                if hasattr(arg, "keys"):
                    filtered_arg = {k: v for k, v in arg.items() if not _is_font_key(k)}
                else:
                    filtered_arg = [(k, v) for k, v in arg if not _is_font_key(k)]
                new_args.append(filtered_arg)
            new_kwargs = {k: v for k, v in kwargs.items() if not _is_font_key(k)}
            orig_update(self, *new_args, **new_kwargs)

        def patched_setdefault(self, key, default=None):
            if _is_font_key(key):
                return self.get(key)
            return orig_setdefault(self, key, default)

        def patched_pop(self, key, *args):
            if _is_font_key(key):
                return self.get(key)
            return orig_pop(self, key, *args)

        matplotlib.RcParams.__setitem__ = patched_setitem
        matplotlib.RcParams.update = patched_update
        matplotlib.RcParams.setdefault = patched_setdefault
        matplotlib.RcParams.pop = patched_pop

        def restore_our_fonts():
            orig_setitem(matplotlib.rcParams, "font.family", "sans-serif")
            orig_setitem(matplotlib.rcParams, "font.sans-serif", list(SANDBOX_FONTS))
            orig_setitem(matplotlib.rcParams, "axes.unicode_minus", False)
            if hasattr(matplotlib, "rcParamsDefault"):
                orig_setitem(matplotlib.rcParamsDefault, "font.family", "sans-serif")
                orig_setitem(matplotlib.rcParamsDefault, "font.sans-serif", list(SANDBOX_FONTS))
                orig_setitem(matplotlib.rcParamsDefault, "axes.unicode_minus", False)

        orig_rcdefaults = matplotlib.rcdefaults

        def patched_rcdefaults():
            orig_rcdefaults()
            restore_our_fonts()

        matplotlib.rcdefaults = patched_rcdefaults
    except Exception as e:
        print(f"Warning: Failed to override matplotlib rcParams: {e}", file=sys.stderr)


def _patch_font_manager_module(font_manager) -> None:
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
            if orig_set_fname:
                orig_set_fname(self, None)
            elif orig_set_file:
                orig_set_file(self, None)

        FontProperties.__init__ = patched_fp_init

        if orig_set_family:
            FontProperties.set_family = lambda self, family: orig_set_family(self, "sans-serif")

        if hasattr(FontProperties, "set_fontname"):
            orig_set_fontname = FontProperties.set_fontname
            FontProperties.set_fontname = lambda self, family: orig_set_fontname(self, "sans-serif")

        if hasattr(FontProperties, "set_name"):
            orig_set_name = FontProperties.set_name
            FontProperties.set_name = lambda self, family: orig_set_name(self, "sans-serif")

        if orig_set_fname:
            FontProperties.set_fname = lambda self, fname: orig_set_fname(self, None)

        if orig_set_file:
            FontProperties.set_file = lambda self, fname: orig_set_file(self, None)
    except Exception as e:
        print(f"Warning: Failed to override matplotlib FontProperties: {e}", file=sys.stderr)


def _patch_figure_module(figure_mod) -> None:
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


class _LazyMatplotlibPatchFinder(importlib.abc.MetaPathFinder):
    """Intercepts matplotlib imports lazily so non-plotting code pays zero import overhead."""

    _TARGET_HOOKS = {
        "matplotlib": _patch_matplotlib_module,
        "matplotlib.font_manager": _patch_font_manager_module,
        "matplotlib.figure": _patch_figure_module,
    }

    def __init__(self) -> None:
        self._in_find_spec = False
        self._intercepted: set[str] = set()

    def find_spec(self, fullname: str, path, target=None):
        if self._in_find_spec or fullname not in self._TARGET_HOOKS or fullname in self._intercepted:
            return None

        if fullname == "matplotlib":
            _prepare_isolated_mpl_config()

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

        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return None

        self._intercepted.add(fullname)
        callback = self._TARGET_HOOKS[fullname]
        orig_exec_module = spec.loader.exec_module

        def _wrapped_exec_module(module):
            orig_exec_module(module)
            callback(module)
            if len(self._intercepted) >= len(self._TARGET_HOOKS) and self in sys.meta_path:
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
        print("Usage: runner.py <code_file_path> <timeout_sec> <memory_limit_mb>", file=sys.stderr)
        sys.exit(2)

    code_file_path = sys.argv[1]
    timeout_sec = int(sys.argv[2])
    memory_limit_mb = int(sys.argv[3])

    # Present clean sys.argv and sys.path (removing /app and pointing to run_dir) to user code
    run_dir = os.getcwd()
    app_dir = os.path.dirname(os.path.abspath(__file__))
    sys.argv = [code_file_path]
    sys.path[:] = [
        p for p in sys.path if p and os.path.abspath(p) != app_dir
    ]
    sys.path.insert(0, run_dir)

    _apply_resource_limits(timeout_sec, memory_limit_mb)
    sys.meta_path.insert(0, _LazyMatplotlibPatchFinder())

    try:
        runpy.run_path(code_file_path, run_name="__main__")
        _auto_save_unsaved_figures()
    except SystemExit as e:
        sys.exit(e.code)
    except Exception:
        import traceback

        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
