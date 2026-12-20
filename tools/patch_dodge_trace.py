"""Say which process loaded the Iris VideoToolbox plugin.

A decoder that is never asked to create an instance and a plugin that was never
loaded into the process that decodes look the same in the log, because the
registration line has no process name. Every line this adds carries the pid and
the process name, so the two can be told apart.
"""
from pathlib import Path
import sys

HELPER = '''
/* dodge: this process's name, for the log (libproc, loaded lazily) */
static const char *
iris_plugin_who(void)
{
	static char name[64];
	int (*proc_name_fn)(int, void *, uint32_t) = NULL;
	void *lib;

	if (name[0] != 0) {
		return name;
	}
	lib = dlopen("/usr/lib/libproc.dylib", RTLD_LAZY);
	if (lib != NULL) {
		*(void **)(&proc_name_fn) = dlsym(lib, "proc_name");
	}
	if (proc_name_fn == NULL || proc_name_fn(getpid(), name, (uint32_t)sizeof(name) - 1u) <= 0) {
		memcpy(name, "?", 2);
	}
	name[sizeof(name) - 1] = 0;
	return name;
}
'''


def change(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf8")
    if text.count(old) != 1:
        raise ValueError(f"unexpected Iris anchor in {path.name}: {old[:60]!r}")
    path.write_text(text.replace(old, new), encoding="utf8", newline="\n")


def patch_inject(inject: Path) -> None:
    source = inject / "videotoolbox_iris.c"
    end_of_log = """\t\t(void)write(STDERR_FILENO, line, len);
\t}
}
"""
    change(source, end_of_log, end_of_log + HELPER)

    change(
        source,
        '\t\tiris_plugin_log("iris_vt: VPU firmware absent (rc=%d flags=0x%x); keeping software VideoToolbox decoders\\n",\n'
        "\t\t    rc, info.flags);",
        '\t\tiris_plugin_log("iris_vt[%d %s]: VPU firmware absent (rc=%d flags=0x%x); keeping software VideoToolbox decoders\\n",\n'
        "\t\t    getpid(), iris_plugin_who(), rc, info.flags);",
    )

    change(
        source,
        '\tiris_plugin_log("iris_vt: registered SM8750 Iris VPU v3.5 decoders (avc1=%d hvc1=%d hev1=%d)\\n",\n'
        "\t    (int)s_avc, (int)s_hvc1, (int)s_hev1);",
        '\tiris_plugin_log("iris_vt[%d %s]: registered SM8750 Iris VPU v3.5 decoders (avc1=%d hvc1=%d hev1=%d)\\n",\n'
        "\t    getpid(), iris_plugin_who(), (int)s_avc, (int)s_hvc1, (int)s_hev1);",
    )

    change(
        source,
        """iris_plugin_init(void)
{
\tregister_iris_videotoolbox_decoders();""",
        """iris_plugin_init(void)
{
\tiris_plugin_log("iris_vt[%d %s]: plugin loaded\\n", getpid(), iris_plugin_who());
\tregister_iris_videotoolbox_decoders();""",
    )


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: patch_dodge_trace.py <userland/src/inject>", file=sys.stderr)
        return 2
    patch_inject(Path(argv[1]))
    print("OnePlus 13 VideoToolbox trace patches applied cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
