"""Say who loaded the Iris VideoToolbox plugin, and who asks the speaker to play.

Two questions the log could not answer before:

  * a decoder that is never asked to create an instance and a plugin that was
    never loaded into the process that decodes look the same, because the
    registration line has no process name;
  * a HAL that is never started and a HAL that is fed silence look the same,
    because only the first start of I/O is said, and every line carries no pid.

Every line this adds carries the pid, and the audio side also says every start
and stop of I/O, so a second audio server (a new pid) can be told from the one
that came up with the system.
"""
from pathlib import Path
import sys

VT_HELPER = '''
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
        raise ValueError(f"unexpected anchor in {path.name} ({text.count(old)} hits): {old[:60]!r}")
    path.write_text(text.replace(old, new), encoding="utf8", newline="\n")


def patch_videotoolbox(inject: Path) -> None:
    source = inject / "videotoolbox_iris.c"
    end_of_log = """\t\t(void)write(STDERR_FILENO, line, len);
\t}
}
"""
    change(source, end_of_log, end_of_log + VT_HELPER)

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

    # How much of the video actually goes through the VPU: one line every 60 frames, not just the
    # first one, because a decoder that stops being fed looks exactly like one that was never used.
    change(
        source,
        '''	if (dec->next_tag == 0) {
\t\tiris_plugin_log("iris_vt[%d]: decode session_id=%u frame_token=%p bytes=%zu\\n",
\t\t    getpid(), dec->session_id, frame_ref, sample_len);
\t}
''',
        '''	if (dec->next_tag == 0) {
\t\tiris_plugin_log("iris_vt[%d]: decode session_id=%u frame_token=%p bytes=%zu\\n",
\t\t    getpid(), dec->session_id, frame_ref, sample_len);
\t}
\t{
\t\t/* dodge: every 60 frames, say the VPU is still being fed */
\t\tstatic uint32_t frames_fed;
\t\tif (++frames_fed % 60u == 0u) {
\t\t\tiris_plugin_log("iris_vt[%d]: %u frames handed to the VPU (session %u, %zu bytes this one)\\n",
\t\t\t    getpid(), frames_fed, dec->session_id, sample_len);
\t\t}
\t}
''',
    )

    # Frames dropped by the decoder are the other half of the answer.
    change(
        source,
        """failed:
\t/* iOS 26 waits for EmitDecodedFrame even after decode_frame returns an error. */""",
        """failed:
\t{
\t\t/* dodge: every 60th dropped frame, say why the frame was dropped */
\t\tstatic uint32_t frames_dropped;
\t\tif (++frames_dropped % 60u == 1u) {
\t\t\tiris_plugin_log("iris_vt[%d]: frame dropped status=%d (%u dropped so far)\\n",
\t\t\t    getpid(), (int)status, frames_dropped);
\t\t}
\t}
\t/* iOS 26 waits for EmitDecodedFrame even after decode_frame returns an error. */""",
    )


def patch_audio(services: Path) -> None:
    source = services / "audio_plugin.c"

    # Which audio server is this? The device opened by a second one has to be seen.
    change(
        source,
        '\tsay("annibale: audio: the speaker is with the HAL (%s: %s)\\n", ANNIBALE_AUDIO_DEVICE, sink < 0 ? strerror(errno) : "open");',
        '\tsay("annibale: audio[%d]: the speaker is with the HAL (%s: %s)\\n", getpid(), ANNIBALE_AUDIO_DEVICE,\n'
        '\t    sink < 0 ? strerror(errno) : "open");',
    )

    # Whether anybody ever attaches to the device: an app that plays and a HAL nobody talks to look
    # the same in a silent speaker, and the two callbacks share one function, so they are split here
    # to tell an arrival from a departure.
    change(
        source,
        """static OSStatus
device_client(__unused AudioServerPlugInDriverRef driver, __unused AudioObjectID object,
    __unused const AudioServerPlugInClientInfo *client)
{
\treturn 0;
}""",
        """static const char *
client_bundle(const AudioServerPlugInClientInfo *client)
{
\tconst char *bundle;

\tif (client == NULL || client->mBundleID == NULL) {
\t\treturn "?";
\t}
\tbundle = CFStringGetCStringPtr(client->mBundleID, kCFStringEncodingUTF8);
\treturn bundle != NULL ? bundle : "?";
}

static OSStatus
device_client(__unused AudioServerPlugInDriverRef driver, AudioObjectID object,
    const AudioServerPlugInClientInfo *client)
{
\tsay("annibale: audio[%d]: client %d (%s) arrived at object %u\\n", getpid(),
\t    client != NULL ? (int)client->mProcessID : -1, client_bundle(client), object);
\treturn 0;
}

static OSStatus
device_client_gone(__unused AudioServerPlugInDriverRef driver, AudioObjectID object,
    const AudioServerPlugInClientInfo *client)
{
\tsay("annibale: audio[%d]: client %d (%s) left object %u\\n", getpid(),
\t    client != NULL ? (int)client->mProcessID : -1, client_bundle(client), object);
\treturn 0;
}""",
    )

    change(
        source,
        "\tNULL, query_interface, add_ref, release, initialize, create_device, destroy_device, device_client, device_client,",
        "\tNULL, query_interface, add_ref, release, initialize, create_device, destroy_device, device_client, device_client_gone,",
    )

    # iOS asks whether a device is running *somewhere* as well as whether it is running, and the
    # answer it gets for "somewhere" decides whether the device may keep a route open. Answering
    # "no such property" leaves the device looking broken after the first stop of I/O.
    change(
        source,
        "\tkAudioDevicePropertyDeviceIsAlive = 'livn', kAudioDevicePropertyDeviceIsRunning = 'goin',",
        "\tkAudioDevicePropertyDeviceIsAlive = 'livn', kAudioDevicePropertyDeviceIsRunning = 'goin',\n"
        "\tkAudioDevicePropertyDeviceIsRunningSomewhere = 'gsrc',",
    )

    change(
        source,
        """\t\tcase kAudioDevicePropertyDeviceIsRunning:
\t\t\tWORD(d->running != 0);
\t\t\tbreak;""",
        """\t\tcase kAudioDevicePropertyDeviceIsRunning:
\t\tcase kAudioDevicePropertyDeviceIsRunningSomewhere:
\t\t\tWORD(d->running != 0);
\t\t\tbreak;""",
    )

    # Every start of I/O, not only the first one: the interesting case is the one that never comes.
    change(
        source,
        """start_io(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, __unused UInt32 client)
{
\tstruct device *d = device_of(object);

\tif (d == NULL || object != d->object) {
\t\treturn kAudioHardwareBadObjectError;
\t}
""",
        """start_io(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, UInt32 client)
{
\tstruct device *d = device_of(object);

\tsay("annibale: audio[%d]: io start object %u client %u\\n", getpid(), object, client);
\tif (d == NULL || object != d->object) {
\t\tsay("annibale: audio[%d]: io start of object %u refused, it is not a device\\n", getpid(), object);
\t\treturn kAudioHardwareBadObjectError;
\t}
""",
    )

    change(
        source,
        """stop_io(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, __unused UInt32 client)
{
\tstruct device *d = device_of(object);

\tif (d == NULL || object != d->object) {
\t\treturn kAudioHardwareBadObjectError;
\t}
""",
        """stop_io(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, UInt32 client)
{
\tstruct device *d = device_of(object);

\tsay("annibale: audio[%d]: io stop object %u client %u\\n", getpid(), object, client);
\tif (d == NULL || object != d->object) {
\t\treturn kAudioHardwareBadObjectError;
\t}
""",
    )

    # Is the server calling us at all? One line every five seconds, whatever the content is, because
    # silence that is being written and a server that never asks look the same in a silent speaker.
    change(
        source,
        """\tconst struct device *d = device_of(stream);

\tif (d == NULL) {
\t\treturn kAudioHardwareBadObjectError;
\t}
""",
        """\tconst struct device *d = device_of(stream);

\t{
\t\t/* dodge: every five seconds, say what the server is doing with us */
\t\tstatic UInt64 last_said;
\t\tstatic UInt64 cycles;
\t\tUInt64 now = mach_absolute_time();
\t\tUInt64 every = (UInt64)(ticks_per_frame * ANNIBALE_AUDIO_RATE * 5.0);

\t\tcycles++;
\t\tif (last_said == 0 || now - last_said >= every) {
\t\t\tlast_said = now;
\t\t\tsay("annibale: audio[%d]: io %llu cycles, %llu frames written, %llu refused, sink %d,"
\t\t\t    " last object %u stream %u op %u frames %u\\n", getpid(), cycles, written, refused, sink,
\t\t\t    object, stream, operation, frames);
\t\t}
\t}
\tif (d == NULL) {
\t\tsay("annibale: audio[%d]: io for stream %u which is not a device\\n", getpid(), stream);
\t\treturn kAudioHardwareBadObjectError;
\t}
""",
    )


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: patch_dodge_trace.py <userland/src>", file=sys.stderr)
        return 2
    src = Path(argv[1])
    patch_videotoolbox(src / "inject")
    patch_audio(src / "services")
    print("OnePlus 13 VideoToolbox and audio trace patches applied cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
