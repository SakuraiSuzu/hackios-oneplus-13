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
        """static Boolean
has_property(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, __unused pid_t client,
    const AudioObjectPropertyAddress *address)
{""",
        """static void
note(AudioObjectID object, UInt32 selector)
{
\tstruct asked {
\t\tAudioObjectID object;
\t\tUInt32 selector;
\t\tunsigned count;
\t};
\tstatic struct asked asked[40];
\tstatic unsigned taken;
\tunsigned i;
\tstruct asked *entry = NULL;

\tfor (i = 0; i < taken; i++) {
\t\tif (asked[i].object == object && asked[i].selector == selector) {
\t\t\tentry = &asked[i];
\t\t\tbreak;
\t\t}
\t}
\tif (entry == NULL && taken < sizeof(asked) / sizeof(asked[0])) {
\t\tentry = &asked[taken++];
\t\tentry->object = object;
\t\tentry->selector = selector;
\t\tentry->count = 0;
\t}
\tif (entry == NULL) {
\t\treturn;
\t}
\tif (++entry->count > 2 && entry->count % 1000 != 0) {
\t\treturn;
\t}
\tsay("annibale: audio[%d]: object %u asked for '%c%c%c%c' (%u times)\\n", getpid(), object,
\t    (int)(selector >> 24 & 0xff), (int)(selector >> 16 & 0xff), (int)(selector >> 8 & 0xff),
\t    (int)(selector & 0xff), entry->count);
}

static Boolean
has_property(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, __unused pid_t client,
    const AudioObjectPropertyAddress *address)
{""",
    )

    change(
        source,
        """\tv = property(object, address, 0, NULL);
\tif (v.size == 0 && !v.empty) {
\t\tunknown(object, address);
\t}
\treturn v.size != 0 || v.empty;""",
        """\tv = property(object, address, 0, NULL);
\tif (v.size == 0 && !v.empty) {
\t\tunknown(object, address);
\t}
\tif (object == OBJECT_SPEAKER) {
\t\tnote(object, address->mSelector);
\t}
\treturn v.size != 0 || v.empty;""",
    )

    change(
        source,
        """\tBoolean settable = false;
\tbool actuator_handled = false;
""",
        """\tBoolean settable = false;
\tbool actuator_handled = false;

\t{
\t\tuint32_t word = 0;
\t\tfloat real = 0;
\t\tint digits = 0;

\t\tif (size == 4 && data != NULL) {
\t\t\t__builtin_memcpy(&word, data, sizeof(word));
\t\t\t__builtin_memcpy(&real, data, sizeof(real));
\t\t\tdigits = (int)(real * 1000);
\t\t}
\t\tsay("annibale: audio[%d]: set of '%c%c%c%c' on object %u by %d, %u bytes = %u/%d.%.3d\\n",
\t\t    getpid(),
\t\t    (int)(address != NULL ? (address->mSelector >> 24) & 0xff : '?'),
\t\t    (int)(address != NULL ? (address->mSelector >> 16) & 0xff : '?'),
\t\t    (int)(address != NULL ? (address->mSelector >> 8) & 0xff : '?'),
\t\t    (int)(address != NULL ? address->mSelector & 0xff : '?'), object, (int)client, size,
\t\t    word, digits / 1000, (digits < 0 ? -digits : digits) % 1000);
\t}
""",
    )

    change(
        source,
        """\t*will_do = operation == kAudioServerPlugInIOOperationReadInput || operation == kAudioServerPlugInIOOperationWriteMix;
\t*in_place = true;
\treturn 0;""",
        """\tsay("annibale: audio[%d]: will do operation %u on object %u for %u\\n", getpid(), operation, object, client);
\t*will_do = operation == kAudioServerPlugInIOOperationReadInput || operation == kAudioServerPlugInIOOperationWriteMix;
\t*in_place = true;
\treturn 0;""",
    )

    change(
        source,
        """static OSStatus
start_io(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, __unused UInt32 client)
{
\tstruct device *d = device_of(object);

\tif (d == NULL || object != d->object) {
\t\treturn kAudioHardwareBadObjectError;
\t}
""",
        """static OSStatus
start_io(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, UInt32 client)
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


    # Where a start of I/O would come from: what the server does between taking the device and
    # starting it. The clock it is handed and the operations it announces say how far it got.
    change(
        source,
        "\tFloat64 ticks_per_period = ticks_per_frame * TIMESTAMP_PERIOD;",
        "\tstatic int asked;\n"
        "\n"
        "\tif (asked < 6) {\n"
        "\t\tasked++;\n"
        "\t\tsay(\"annibale: audio[%d]: zero time stamp asked (part %d) on object %u\\n\", getpid(), asked, object);\n"
        "\t}\n"
        "\tFloat64 ticks_per_period = ticks_per_frame * TIMESTAMP_PERIOD;",
    )

    change(
        source,
        """static OSStatus
begin_end_io_operation(__unused AudioServerPlugInDriverRef driver, __unused AudioObjectID object, __unused UInt32 client,
    __unused UInt32 operation, __unused UInt32 frames, __unused const AudioServerPlugInIOCycleInfo *cycle)
{
\treturn 0;
}""",
        """static OSStatus
begin_end_io_operation(__unused AudioServerPlugInDriverRef driver, __unused AudioObjectID object, __unused UInt32 client,
    UInt32 operation, UInt32 frames, __unused const AudioServerPlugInIOCycleInfo *cycle)
{
\tstatic int told;

\tif (told < 4) {
\t\ttold++;
\t\tsay(\"annibale: audio[%d]: io operation %u begins or ends, %u frames, object %u\\n\", getpid(), operation,
\t\t    frames, object);
\t}
\treturn 0;
}""",
    )


    # What the negotiation actually asks and what it is told, once for each question and answer:
    # a client that gives up before a start of I/O gives up somewhere in here.
    change(
        source,
        """static void
unknown(AudioObjectID object, const AudioObjectPropertyAddress *address)""",
        """static void
trace_call(const char *what, AudioObjectID object, UInt32 selector, long status)
{
\tstruct seen {
\t\tconst char *what;
\t\tAudioObjectID object;
\t\tUInt32 selector;
\t\tlong status;
\t};
\tstatic struct seen seen[96];
\tstatic unsigned count;
\tunsigned i;

\tfor (i = 0; i < count; i++) {
\t\tif (seen[i].object == object && seen[i].selector == selector && seen[i].status == status &&
\t\t    strcmp(seen[i].what, what) == 0) {
\t\t\treturn;
\t\t}
\t}
\tif (count >= sizeof(seen) / sizeof(seen[0])) {
\t\treturn;
\t}
\tseen[count].what = what;
\tseen[count].object = object;
\tseen[count].selector = selector;
\tseen[count].status = status;
\tcount++;
\tsay("annibale: audio[%d]: %s object %u '%c%c%c%c' -> %ld\\n", getpid(), what, (unsigned)object,
\t    (int)(selector >> 24 & 0xff), (int)(selector >> 16 & 0xff), (int)(selector >> 8 & 0xff),
\t    (int)(selector & 0xff), status);
}

static void
unknown(AudioObjectID object, const AudioObjectPropertyAddress *address)""",
    )

    change(
        source,
        """\t*size = property(object, address, qualifier_size, qualifier).size;
\treturn 0;""",
        """\t*size = property(object, address, qualifier_size, qualifier).size;
\ttrace_call("size", object, address->mSelector, (long)*size);
\treturn 0;""",
    )

    change(
        source,
        """\tpthread_mutex_unlock(&lock);
\t*size = v.size;
\treturn 0;
}""",
        """\tpthread_mutex_unlock(&lock);
\t*size = v.size;
\ttrace_call("data", object, address->mSelector, (long)v.size);
\treturn 0;
}""",
    )

    change(
        source,
        """\t\t*settable = address->mSelector == kAudioStreamPropertyIsActive ||
\t\t    address->mSelector == kAudioStreamPropertyVirtualFormat || address->mSelector == kAudioStreamPropertyPhysicalFormat;
\t}
\treturn 0;
}""",
        """\t\t*settable = address->mSelector == kAudioStreamPropertyIsActive ||
\t\t    address->mSelector == kAudioStreamPropertyVirtualFormat || address->mSelector == kAudioStreamPropertyPhysicalFormat;
\t}
\ttrace_call("settable", object, address->mSelector, *settable ? 1 : 0);
\treturn 0;
}""",
    )


    # The questions themselves, in the order they are asked, for the speaker and its streams only: a
    # client that arrives, sets the volume and leaves asked one of these and did not like the answer.
    # Twelve of each question per session, and the budget is renewed at every start of I/O, so one
    # question that the boot asks in a loop cannot eat the room the failure needs.
    change(
        source,
        """static struct value
property(AudioObjectID object, const AudioObjectPropertyAddress *address, UInt32 qualifier_size, const void *qualifier)
{
\tUInt32 selector = address->mSelector, scope = address->mScope;""",
        """struct spy_seen {
\tUInt32 selector, scope, element;
\tunsigned count;
};

static struct spy_seen spy_seen[24];
static unsigned spy_taken, spy_told;

static void
spy_reset(void)
{
\tspy_taken = spy_told = 0;
}

static void
spy(AudioObjectID object, const AudioObjectPropertyAddress *address)
{
\tUInt32 selector = address->mSelector;
\tunsigned i;
\tstruct spy_seen *e = NULL;

\tif (spy_told >= 1200 || (object != 2 && object != 3 && object != 4 && object != 11)) {
\t\treturn;
\t}
\tfor (i = 0; i < spy_taken; i++) {
\t\tif (spy_seen[i].selector == selector && spy_seen[i].scope == address->mScope &&
\t\t    spy_seen[i].element == address->mElement) {
\t\t\te = &spy_seen[i];
\t\t\tbreak;
\t\t}
\t}
\tif (e == NULL && spy_taken < sizeof(spy_seen) / sizeof(spy_seen[0])) {
\t\te = &spy_seen[spy_taken++];
\t\te->selector = selector;
\t\te->scope = address->mScope;
\t\te->element = address->mElement;
\t\te->count = 0;
\t}
\tif (e == NULL || ++e->count > 12) {
\t\treturn;
\t}
\tspy_told++;
\tsay(\"annibale: audio[%d]: asks object %u '%c%c%c%c' scope %u elem %u (%u)\\n\", getpid(), (unsigned)object,
\t    (int)(selector >> 24 & 0xff), (int)(selector >> 16 & 0xff), (int)(selector >> 8 & 0xff),
\t    (int)(selector & 0xff), (unsigned)address->mScope, (unsigned)address->mElement, e->count);
}

static struct value
property(AudioObjectID object, const AudioObjectPropertyAddress *address, UInt32 qualifier_size, const void *qualifier)
{
\tUInt32 selector = address->mSelector, scope = address->mScope;""",
    )

    change(
        source,
        """\tUInt32 selector = address->mSelector, scope = address->mScope;
\tconst struct device *d = device_of(object);""",
        """\tUInt32 selector = address->mSelector, scope = address->mScope;
\tconst struct device *d = device_of(object);

\tspy(object, address);""",
    )

    # The server is told that the device started and stopped, because it is the server that has to ask
    # again after a stop; without the word it can sit on a device it believes is still running.
    change(
        source,
        """static OSStatus
start_io(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, UInt32 client)
{
\tstruct device *d = device_of(object);""",
        """static void
tell_running(struct device *d)
{
\tAudioObjectPropertyAddress running_changed[2] = {
\t\t{ kAudioDevicePropertyDeviceIsRunning, kAudioObjectPropertyScopeGlobal, 0 },
\t\t{ kAudioDevicePropertyDeviceIsRunningSomewhere, kAudioObjectPropertyScopeGlobal, 0 },
\t};

\tsay(\"annibale: audio[%d]: running now %u on object %u\\n\", getpid(), d->running, (unsigned)d->object);
\tif (host != NULL) {
\t\thost->PropertiesChanged(host, d->object, 2, running_changed);
\t}
}

static OSStatus
start_io(__unused AudioServerPlugInDriverRef driver, AudioObjectID object, UInt32 client)
{
\tstruct device *d = device_of(object);""",
    )

    change(
        source,
        """\tsay(\"annibale: audio[%d]: io start object %u client %u\\n\", getpid(), object, client);""",
        """\tspy_reset();
\tsay(\"annibale: audio[%d]: io start object %u client %u\\n\", getpid(), object, client);""",
    )

    change(
        source,
        """\t\tif (d->object == OBJECT_CODEC) {
\t\t\tcodec_open();
\t\t}
\t}
\tpthread_mutex_unlock(&lock);
\treturn 0;
}""",
        """\t\tif (d->object == OBJECT_CODEC) {
\t\t\tcodec_open();
\t\t}
\t}
\tpthread_mutex_unlock(&lock);
\ttell_running(d);
\treturn 0;
}""",
    )

    change(
        source,
        """\t\t}
\t}
\tpthread_mutex_unlock(&lock);
\treturn 0;
}""",
        """\t\t}
\t}
\tpthread_mutex_unlock(&lock);
\ttell_running(d);
\treturn 0;
}""",
    )

    # The clock the server is handed must not run backwards across a stop of I/O. A second start
    # that re-anchored periods to 0 handed the server a sample time that went from (say) 109k
    # frames back to 0, and the mix engine answered by feeding silence to the speaker. Carry the
    # sample time already handed out forward, so the clock only ever advances.
    change(
        source,
        "\tUInt64 periods;                 /* whole timestamp periods since */\n"
        "\tUInt64 seed;                    /* changes whenever StartIO establishes a new time line */\n"
        "};",
        "\tUInt64 periods;                 /* whole timestamp periods since */\n"
        "\tUInt64 seed;                    /* changes whenever StartIO establishes a new time line */\n"
        "\tFloat64 carried;                /* sample time handed out before this start of I/O */\n"
        "};",
    )

    # Roll the played periods into carried when the last client stops, not when the
    # next one starts: at StartIO the periods count still covers the idle gap, so
    # carrying it there hands out phantom frames and lets sample_time run ahead of
    # the device. Only frames actually written while running belong in carried.
    change(
        source,
        "\tif (d->running != 0 && --d->running == 0) {\n"
        "\t\tif (d->object == OBJECT_CODEC) {",
        "\tif (d->running != 0 && --d->running == 0) {\n"
        "\t\td->carried += (Float64)d->periods * TIMESTAMP_PERIOD;\n"
        "\t\td->periods = 0;\n"
        "\t\tif (d->object == OBJECT_CODEC) {",
    )

    change(
        source,
        "\t*sample_time = (Float64)d->periods * TIMESTAMP_PERIOD;",
        "\t*sample_time = d->carried + (Float64)d->periods * TIMESTAMP_PERIOD;",
    )

    # While nothing is running, freeze the frame clock instead of advancing periods
    # over the idle gap (that would feed phantom frames back into sample_time).
    change(
        source,
        "\t} else if (now > d->anchor && ticks_per_period > 0.0) {",
        "\t} else if (d->running > 0 && now > d->anchor && ticks_per_period > 0.0) {",
    )

    # host_time must keep advancing even while the frame clock is frozen, otherwise
    # the anchor + frozen periods expression steps back to the last start time.
    change(
        source,
        "\t*host_time = d->anchor + (UInt64)((Float64)d->periods * ticks_per_period);",
        "\t*host_time = now;",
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
