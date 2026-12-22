"""Connect the .402 GPR transport, AudioReach player and PJZ110 AW88230 pair."""
import hashlib
from pathlib import Path
import shutil

from patch_dodge_radio import change


def section(path: Path, first: str, last: str, new: str) -> None:
    text = path.read_text(encoding="utf8")
    start = text.index(first)
    end = text.index(last, start)
    path.write_text(text[:start] + new + text[end:], encoding="utf8")


def patch_sound(kdir: Path, repo: Path, speaker: Path) -> None:
    dev = kdir / "xnu/files/bsd/dev"
    board = dev / "dodge"
    ann = dev / "annibale"
    raw = speaker.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != "314cb01fe5b656e28b83ebdbd6275e841782a907dbd241a162a90422b4a089dc":
        raise ValueError("expected 63fc2b4 speaker driver with a13be6f board patch")
    amp = board / "dodge_speaker.c"
    source = raw.decode().split("/* ---- speaker_probe=N:")[0].replace("hakios_speaker_", "dodge_speaker_")
    amp.write_text(source, encoding="utf8")
    change(amp, "#include <sys/hakios.audio.h>", """#include <sys/annibale_audio.h>
bool dodge_speaker_prepare(const uint8_t *, uint64_t);
bool dodge_speaker_start(void);
bool dodge_speaker_volume(uint32_t, uint32_t);
bool dodge_speaker_healthy(void);
uint32_t dodge_speaker_monitor(bool);
void dodge_speaker_stop(void);
void dodge_speaker_quiesce(void);""")
    change(amp, "static uint32_t probe_level;", "")
    # R33: one unacknowledged SYSST read immediately after AMPPD
    # release stopped the sink. Distinguish NACK after an idle STOP
    # from a busy bus, an unreadable control or an actual fault word.
    change(amp, """register_read(uint8_t address, uint8_t reg, uint16_t *value)
{
\tbool answered;""", """register_read_once(uint8_t address, uint8_t reg, uint16_t *value, bool *nack)
{
\tbool answered;
\tif (nack) *nack = false;""")
    change(amp, """\ti2c_stop();
\tbus_give_back();
\treturn answered;
}

static bool
register_write(""", """\ti2c_stop();
\tif (nack && !answered) *nack = level(PIN_SCL) && level(PIN_SDA);
\tbus_give_back();
\treturn answered;
}

static bool
register_read(uint8_t address, uint8_t reg, uint16_t *value)
{
\treturn register_read_once(address, reg, value, NULL);
}

static bool
register_write(""")
    change(amp, """bool
dodge_speaker_start(void)
{""", """/* Only during the muted startup poll. A valid status, including any
 * reported fault, is final. Never repeat a write or a read-clear IRQ. */
static bool
dodge_muted_status(struct amplifier *a, uint16_t *status, bool *retried)
{
\tbool nack;
\tif (register_read_once(a->address, AW_SYSST, status, &nack)) return true;
\tif (!nack || *retried || leaving || broken || !a->prepared || !a->started) return false;
\t*retried = true;
\tspin_us(100);
\tuint16_t control = 0;
\tif (!register_read(a->address, AW_SYSCTRL, &control) || control != 0xf340) return false;
\tbool ok = register_read(a->address, AW_SYSST, status);
\tsay("speaker: muted status retry slot %u answered %u\\n", a->device, (unsigned)ok);
\treturn ok;
}

bool
dodge_speaker_start(void)
{""")
    change(amp, """\t\t\tif ((status & SYSST_PLL_CHECK) == SYSST_PLL_CHECK) {""",
           """\t\t\tif (status & (SYSST_FAULTS & ~SYSST_NOCLKS)) {
\t\t\t\tpower_down_now("fault before amplifier enable");
\t\t\t\treturn false;
\t\t\t}
\t\t\tif ((status & SYSST_PLL_CHECK) == SYSST_PLL_CHECK) {""")
    change(amp, """\t\twait_ms(1);
\t\tfor (tries = 0; tries < STATUS_TRIES; tries++) {""",
           """\t\twait_ms(1);
\t\tbool retried = false;
\t\tfor (tries = 0; tries < STATUS_TRIES; tries++) {""")
    change(amp, """\t\t\tif (faulty(a, &status)) {
\t\t\t\tbreak;
\t\t\t}
\t\t\tif ((status & SYSST_CHECK) == SYSST_CHECK) {""", """\t\t\tif (!dodge_muted_status(a, &status, &retried)) {
\t\t\t\tpower_down_now("muted status unavailable");
\t\t\t\treturn false;
\t\t\t}
\t\t\tif (status & SYSST_FAULTS) break;
\t\t\tif ((status & SYSST_CHECK) == SYSST_CHECK) {""")
    # 5D0D overlay 5: sound-channel 0 at 34, 1 at 35.
    change(amp, '0x35, .device = 0, .where = "0x35, slot 0"', '0x34, .device = 0, .where = "0x34, slot 0"')
    change(amp, '0x34, .device = 1, .where = "0x34, slot 1"', '0x35, .device = 1, .where = "0x35, slot 1"')
    change(amp, "\t\tconst uint8_t *block = acf + offset;",
           "\t\tif (offset > size || length > size - offset) return false;\n\t\tconst uint8_t *block = acf + offset;")
    change(amp, "ACF_BLOCK_HEADER + data_length > length || data_length != 4 + 4 * count || count > 96",
           "count > 96 || data_length != 4 + 4 * count || data_length > length - ACF_BLOCK_HEADER")
    change(amp, "\tbroken = false;", """\tif (!tlmm || size != 1792 || !acf || !acf_profiles(acf, size)) return false;
\tbroken = false;""")
    change(amp, "\tif (!acf_profiles(acf, size)) {\n\t\treturn false;\n\t}", "")
    change(amp, 'if (strcmp(amplifier_name(id), "an amplifier this list does not know") == 0)', 'if (id != 0x2308)')
    section(amp, '\t\tif (!id) {', '\t\tsay("speaker: the amplifier %s: chip ID',
            '\t\tif (!id) { power_down_now("missing AW88230"); return false; }\n')
    section(amp, '\t\t/* a flaky neighbour', '\t}\n\tif (!register_read(a->address, reg, &after))',
            '\t\tpower_down_now("amplifier write failed");\n\t\treturn false;\n')
    change(amp, "\t\ta->missing = true;         /* its brother plays alone, as with a refused write */",
           '\t\tpower_down_now("amplifier readback failed");')
    change(amp, "\t\t\t\tbreak;              /* this one is missing now; the other plays alone */",
           "\t\t\t\treturn false;")
    change(amp, "\tif (!get(a, AW_SYSST, status)) {\n\t\treturn true;",
           "\tif (!get(a, AW_SYSST, status)) {\n\t\t*status = 0xffff;\n\t\treturn true;")
    # R34: one unanswered read of a configuration register powered both
    # amplifiers down mid-start (0x08 <- 0x45d0 NOT READ BACK) while 0x04
    # answered in the same breath. A single NACK is not a fault: retry the
    # read before giving up on the pair.
    change(amp, """\tif (!register_read(a->address, reg, &after)) {
\t\tsay("speaker: the amplifier %s: %#04x <- %#06x, NOT READ BACK\\n", a->where, reg, value);
\t\tpower_down_now("amplifier readback failed");
\t\treturn false;
\t}""", """\tif (!register_read(a->address, reg, &after)) {
\t\tunsigned retried;
\t\tfor (retried = 0; retried < 4; retried++) {
\t\t\tspin_us(500);
\t\t\tif (register_read(a->address, reg, &after)) break;
\t\t}
\t\tsay("speaker: the amplifier %s: %#04x <- %#06x, %s (%u retries)\\n", a->where, reg, value,
\t\t    retried < 4 ? "the read answered again" : "NOT READ BACK", retried);
\t\tif (retried == 4) {
\t\t\tpower_down_now("amplifier readback failed");
\t\t\treturn false;
\t\t}
\t}""")
    change(amp, """\t\tsay("speaker: the amplifier %s: 0x04 <- %#06x, reads %#06x\\n", a->where, value, after);
\t\ta->started = false;""", """\t\tsay("speaker: the amplifier %s: 0x04 <- %#06x, reads %#06x\\n", a->where, value, after);
\t\tuint16_t down = SYSCTRL_PWDN | SYSCTRL_AMPPD | SYSCTRL_HMUTE;
\t\ta->started = after == 0xffff || (after & down) != down;
\t\tif (a->started) say("speaker: slot %u shutdown not confirmed\\n", a->device);""")
    change(amp, "\t\tif (faulty(a, &status)) {\n\t\t\tsay(\"speaker: the amplifier %s: status %#06x\\n\", a->where, status);",
           """\t\tif (faulty(a, &status)) {
\t\t\tif (!status) { power_down_now("unreadable amplifier"); return false; }
\t\t\tsay("speaker: the amplifier %s: status %#06x\\n", a->where, status);""")
    files = kdir / "xnu26/patches/04-bsd%conf%files.patch"
    change(files, "@@ -108,6 +108,76 @@ bsd/dev/munge.c", "@@ -108,6 +108,77 @@ bsd/dev/munge.c")
    change(files, "+bsd/dev/dodge/dodge_battery_adsp.c\tstandard\n",
           "+bsd/dev/dodge/dodge_battery_adsp.c\tstandard\n+bsd/dev/dodge/dodge_speaker.c\tstandard\n")
    loader = kdir / "xnu/files/osfmk/arm64/loader_return.c"
    change(loader, "\tannibale_wifi_quiesce();", """\textern void dodge_speaker_quiesce(void);
\tif (cpus_stopped && dodge_dsp_retained()) dodge_speaker_quiesce();
\tannibale_wifi_quiesce();""")
    power = board / "dodge_battery_adsp.c"
    change(power, "    step_gpr();", """    if (step_gpr() && option("dodge_sound") == 1) {
     extern void annibale_audio_reach_init(void);
     annibale_audio_reach_init();
     /* The dodge branch of annibale_audio_init() never called the microphone: the
      * DMIC side follows AudioReach up, and /dev/annibale-mic only appears then. */
     extern void annibale_mic_init(void);
     if (option("mic") == 1) annibale_mic_init();
    }""")
    change(power, " return audio_up;", """ return audio_up && !link_failed && !stopping && !glink.broken &&
     glink.channel[CHANNEL_GPR].open && glink.channel[CHANNEL_PMIC].open;""")
    change(power, " gpr_tap = tap;", " __atomic_store_n(&gpr_tap, tap, __ATOMIC_RELEASE);")
    change(power, " if (gpr_tap != NULL && (h.packet & 15) == 0 && header_size >= sizeof(h)",
           """ void (*tap)(const uint8_t *, uint32_t) = __atomic_load_n(&gpr_tap, __ATOMIC_ACQUIRE);
 if (tap && (h.domains & 0xffff) == 0x0203 && (h.packet & 15) == 0 && header_size == sizeof(h)""")
    change(power, "  gpr_tap(data, length);", "  tap(data, length);")

    # Use the K90 command matcher and queue, not a second GLINK reader.
    dsp = ann / "annibale_adsp.c"
    change(dsp, "void annibale_adsp_init(void);", """extern bool platform_is_dodge(void);
extern bool batt_dsp_audio_up(void);
extern void batt_dsp_gpr_tap(void (*)(const uint8_t *, uint32_t));
extern int batt_dsp_gpr_send(const void *, uint32_t);
void annibale_adsp_init(void);""")
    change(dsp, """\tif (pkt == NULL || len < 24 || len > 544 || !adsp_hw_up ||
\t    glink_our_q == 0 || glink_gpr_our_cid == 0 || glink_gpr_their_cid == 0) {""",
           """\tbool dodge = platform_is_dodge();
\tif (!pkt || len < 24 || len > (dodge ? 1024u : 544u)) return false;
\tif (dodge ? !batt_dsp_audio_up() : (!adsp_hw_up ||
\t    glink_our_q == 0 || glink_gpr_our_cid == 0 || glink_gpr_their_cid == 0)) {""")
    change(dsp, """\tipcc_ring(IPCC_CLIENT_LPASS, IPCC_SIGNAL_GLINK);

\tif (adsp_hw_up && glink_our_q != 0 && glink_gpr_our_cid != 0) {""",
           """\tif (!dodge) ipcc_ring(IPCC_CLIENT_LPASS, IPCC_SIGNAL_GLINK);
\tif (dodge) {
\t\tsent = batt_dsp_gpr_send(pkt, len) == 0;
\t} else if (adsp_hw_up && glink_our_q != 0 && glink_gpr_our_cid != 0) {""")
    change(dsp, "\t\tif (adsp_hw_up) {\n\t\t\tglink_poll_rx();\n\t\t}\n\t\tlck_mtx_lock(&aadsp_gpr_lock);",
           "\t\tif (!dodge && adsp_hw_up) glink_poll_rx();\n\t\tlck_mtx_lock(&aadsp_gpr_lock);")
    change(dsp, "\tgpr_event_handler = handler;", """\tgpr_event_handler = handler;
\tif (platform_is_dodge()) batt_dsp_gpr_tap(handle_incoming_gpr);""")
    change(dsp, "bool annibale_adsp_gpr_ready(void)\n{",
           "bool annibale_adsp_gpr_ready(void)\n{\n\tif (platform_is_dodge()) return batt_dsp_audio_up();")

    reach = ann / "annibale_audio_reach.c"
    shutil.copy2(repo / "kernel/files/bsd/dev/dodge/dodge_audio_dma.inc", ann)
    change(reach, "struct gpr_pkt {", """#include "dodge_audio_dma.inc"
extern bool platform_is_dodge(void);
extern bool dodge_speaker_prepare(const uint8_t *, uint64_t);
extern bool dodge_speaker_start(void);
extern void dodge_speaker_stop(void);
extern bool dodge_speaker_healthy(void);
extern uint32_t dodge_speaker_monitor(bool);
extern const uint8_t *annibale_image_file(const char *, const char *, uint64_t *, int *);
static const uint8_t *dodge_acf;
static bool dodge_power(bool on)
{
\tif (!on) { dodge_speaker_stop(); return true; }
\t/* A refused start leaves both amplifiers powered down and the driver
\t * "broken"; prepare() is the only way back. One transient NACK on the
\t * I2C bus used to end playback for the rest of the boot. */
\tfor (unsigned attempt = 0; attempt < 3; attempt++) {
\t\tif (!annibale_adsp_gpr_ready()) break;
\t\tif (dodge_speaker_start() && dodge_speaker_healthy()) return true;
\t\tdodge_speaker_stop();
\t\tif (attempt == 2) break;
\t\tsay("OnePlus speaker startup refused; resetting the pair and trying again\\n");
\t\tif (!dodge_speaker_prepare(dodge_acf, 1792)) break;
\t}
\t__atomic_store_n(&reach_write_failed, true, __ATOMIC_RELEASE);
\treturn false;
}

struct gpr_pkt {""")
    change(reach, "raw_len > sizeof(struct gpr_pkt)", "raw_len > sizeof(((struct gpr_pkt *)0)->buf)")
    change(reach, "\tif (p.len > 512) {", """\t/* The OnePlus firmware accepts the complete graph in-band. */
\tif (!platform_is_dodge() && p.len > 512) {""")
    change(reach, "} else if (p.len <= BUFFER_BYTES - CMD_OFFSET) {",
           "} else if (!platform_is_dodge() && p.len <= BUFFER_BYTES - CMD_OFFSET) {")
    change(reach, "5000u : 250u;", "5000u : platform_is_dodge() ? 1500u : 250u;")
    change(reach, "static const struct reach_module play_mods[] = {",
           """static const struct reach_module oneplus[] = {
\t\t{ MOD_WR_SHMEM, IID_PLAY_SHMEM, 1, 1 }, { MOD_PCM_DEC, IID_PLAY_DEC, 1, 1 },
\t\t{ MOD_PCM_CNV, IID_PLAY_CNV, 1, 1 }, { 0x07001002, 0x6004, 1, 1 },
\t\t{ 0x07001015, 0x6005, 1, 1 }, { 0x0700101a, 0x6006, 1, 1 }
\t};
\tstatic const struct reach_link chain[] = {
\t\t{ 0x6001, 0x6002 }, { 0x6002, 0x6003 }, { 0x6003, 0x6004 },
\t\t{ 0x6004, 0x6005 }, { 0x6005, 0x6006 }, { 0x6006, IID_SPEAKER_I2S }
\t};
\tstatic const struct reach_module play_mods[] = {""")
    change(reach, "\tgpr_graph_open(&p, SG_PLAY, 2, play_mods, 3, play_links, 3);",
           """\tif (platform_is_dodge()) gpr_graph_open(&p, SG_PLAY, 2, oneplus, 6, chain, 6);
\telse gpr_graph_open(&p, SG_PLAY, 2, play_mods, 3, play_links, 3);""")
    change(reach, "\tif (!wait_for_spf_ready(&p)) return false;",
           "\tif (!platform_is_dodge() && !wait_for_spf_ready(&p)) return false;")
    change(reach, """\tif (!gpr_graph_cmd(OP_GRAPH_START, SG_SPEAKER, "START SG_SPEAKER")) return false;
\tif (!gpr_graph_cmd(OP_GRAPH_PREPARE, SG_PLAY, "PREPARE SG_PLAY")) return false;""",
           """\tif (!gpr_graph_cmd(OP_GRAPH_PREPARE, SG_PLAY, "PREPARE SG_PLAY")) return false;
\tif (platform_is_dodge()) {
\t\tfor (unsigned i = 0; i < 3; i++) {
\t\t\tgpr_begin(&p, OUR_PORT, 2, 0x0100100f);
\t\t\tcmd = gpr_cmd_begin(&p);
\t\t\tat = gpr_param_begin(&p, 2, i ? 0x08001032 : 0x0800102c);
\t\t\tif (i) gpr_put32(&p, i);
\t\t\telse {
\t\t\t\tgpr_put32(&p, 1); gpr_put32(&p, 3); gpr_put32(&p, RATE * 64);
\t\t\t\tgpr_put32(&p, 1); gpr_put32(&p, 0);
\t\t\t}
\t\t\t/* PRM resource requests have an exact byte count, unlike
\t\t\t * the aligned graph parameter lists. The sink can already
\t\t\t * own these resources; require both starts and silent DMA. */
\t\t\tgpr_set32(&p, at + 8, p.len - at - 16);
\t\t\tgpr_cmd_end(&p, cmd); gpr_finish(&p);
\t\t\trop = 0;
\t\t\tbool voted = annibale_audio_reach_send_cmd(p.buf, p.len, "MI2S resources", &rop, rwords, 4);
\t\t\tif (rop != 0x02001002 || (!voted &&
\t\t\t    (rwords[0] != (i ? 0x08001032u : 0x0800102cu) || rwords[1] != 1))) return false;
\t\t}
\t}
\tif (!gpr_graph_cmd(OP_GRAPH_START, SG_SPEAKER, "START SG_SPEAKER")) return false;""")
    change(reach, "\t/* Prime smart amplifiers", """\tif (platform_is_dodge()) {
\t\t/* Verify a silent, completed DMA period before touching either amp. */
\t\tif (!send_audio_period(0) || (smmu_rd(dodge_pcm_cb + 0x58) & 0xc00001feu)) return false;
\t\tif (!dodge_speaker_prepare(dodge_acf, 1792)) return false;
\t\tsay("OnePlus 13 stereo ready, AW88230 pair in standby\\n");
\t\treturn true;
\t}
\t/* Prime smart amplifiers""")
    text = reach.read_text(encoding="utf8")
    start = text.index("static void\nreach_feeder_thread(")
    feeder = text[start:].replace("annibale_audio_amp_power(", "reach_amp_power(")
    reach.write_text(text[:start] + """static bool
reach_amp_power(bool on)
{
\treturn platform_is_dodge() ? dodge_power(on) : annibale_audio_amp_power(on);
}

""" + feeder, encoding="utf8")
    change(reach, "\t\t\tannibale_audio_amp_set_volume(vol_below, vol_muted);",
           "\t\t\tif (!platform_is_dodge()) annibale_audio_amp_set_volume(vol_below, vol_muted);")
    # Both startup sites follow the same terminal path. Once power
    # is refused, never send a queued sound period or retry power-up.
    for indent in ("\t" * 5, "\t" * 4):
        anchor = "\n" + indent + "\tamp_retry_cooldown = 50;"
        change(reach, anchor, f"""
{indent}\tif (platform_is_dodge()) {{
{indent}\t\t__atomic_store_n(&reach_stream_active, false, __ATOMIC_RELAXED);
{indent}\t\tsay("amplifier startup failed; playback stopped\\n");
{indent}\t\tthread_terminate(current_thread());
{indent}\t\treturn;
{indent}\t}}""" + anchor)
    change(reach, "\tbool report_drain = false;", "\tbool report_drain = false;\n\tuint32_t monitored = 0;")
    change(reach, "\t\tif (__atomic_load_n(&reach_write_failed, __ATOMIC_ACQUIRE)) {",
           """\t\tif (platform_is_dodge() && !annibale_adsp_gpr_ready())
\t\t\t__atomic_store_n(&reach_write_failed, true, __ATOMIC_RELEASE);
\t\tif (__atomic_load_n(&reach_write_failed, __ATOMIC_ACQUIRE)) {""")
    change(reach, "\t\tbool active = (backlog > 0)", """\t\tif (platform_is_dodge() && amp_powered && done - monitored >= 50) {
\t\t\tmonitored = done;
\t\t\tif (!dodge_speaker_healthy()) {
\t\t\t\t__atomic_store_n(&reach_write_failed, true, __ATOMIC_RELEASE);
\t\t\t\tcontinue;
\t\t\t}
\t\t\tannibale_guard_monitor(dodge_speaker_monitor(false));
\t\t}
\t\tbool active = (backlog > 0)""")
    change(reach, "\t/* 1. Start or attach to SM8750 LPASS ADSP */",
           """\tif (platform_is_dodge()) {
\t\tif (!annibale_adsp_gpr_ready() || reach_buffer || !audio_spin_lock || !cmd_oob_lock) return;
\t\tuint64_t bytes = 0;
\t\tint disk = -1;
\t\tdodge_acf = annibale_image_file("fw", "aw882xx_acf.bin", &bytes, &disk);
\t\tif (!dodge_acf || bytes != 1792 || disk != 1) return;
\t\tsmmu_vbase = ml_io_map(APPS_SMMU_PHYS, APPS_SMMU_SIZE);
\t\tif (!smmu_vbase) return;
\t\tannibale_apps_smmu_lock();
\t\tbool ok = dodge_pcm_map();
\t\tannibale_apps_smmu_unlock();
\t\tif (!ok) { say("OnePlus PCM domain not available\\n"); return; }
\t\tannibale_guard_pcm_volume();
\t} else {
\t/* 1. Start or attach to SM8750 LPASS ADSP */""")
    change(reach, "\t/* 4. Allocate local PCM ring", "\t}\n\n\t/* 4. Allocate local PCM ring")
    change(reach, "\t/* No gain before the guard:", "\tif (!ring_storage) return;\n\t/* No gain before the guard:")
    change(reach, "\t\tuint32_t val = *(volatile uint32_t *)reg;\n\t\tval = (val & ~(0x3ffu)) | i2s_pins[i].cfg;",
           """\t\tuint32_t val = *(volatile uint32_t *)reg;
\t\tuint32_t enabled = platform_is_dodge() ? (1u << 2) | (1u << 6) | (i == 3) : i2s_pins[i].cfg;
\t\tval = (val & ~(0x3ffu)) | enabled;""")
    change(reach, "\t(void)annibale_audio_amp_probe();", "\tif (!platform_is_dodge()) (void)annibale_audio_amp_probe();")
    text = reach.read_text(encoding="utf8")
    send = "\tgpr_begin(&p, OUR_PORT, IID_PLAY_SHMEM, OP_WRITE);"
    if text.count(send) != 2:
        raise ValueError("expected both synchronous and asynchronous PCM paths")
    text = text.replace(send, """\tif (platform_is_dodge()) {
\t\tif (!dodge_pcm_cb || slot >= SLOTS || (smmu_rd(dodge_pcm_cb + 0x58) & 0xc00001feu)) return false;
\t\tFlushPoC_DcacheRegion((vm_offset_t)dodge_pcm + slot * PERIOD_BYTES, PERIOD_BYTES);
\t}
""" + send)
    reach.write_text(text, encoding="utf8")
