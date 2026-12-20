#!/usr/bin/env python3
"""Patch the upstream XNU kernel for OnePlus 13 (dodge / SM8750).

Run against baseline/hackios-xnu-kernel BEFORE `xnu26/apply.sh`.
Upstream files and interfaces use `annibale` (Redmi K90). Match them exactly;
the added board checks and the OnePlus touch driver have their own names.
1. Platform detection (`annibale_input.c` / `annibale_input.h` / `GenericARMPE.cpp`):
   - Distinguish `dodge` vs `annibale` by `/arm-io/device_type` (never guess by shared SM8750 GIC).
   - Keep `annibale_platform_is_annibale()` for upstream callers; add `platform_is_dodge()` and `platform_is_sm8750()`.
   - Warm cache in `GenericARMPE::start()` before framebuffer starts.
2. Shared SM8750 GPU path (`annibale_gpu_dispatch.c`, `AnnibaleGPU.cpp`, `AnnibaleGPUSubmit.inc`, `adreno8_zap.c`):
   - Allow `platform_is_sm8750()` for all Adreno 830 dispatch/IOKit paths.
   - Replace unaligned `memcpy`/`memset` in `adreno8_zap.c` with natural-aligned `zap_write()`/`zap_zero()`.
3. Board-isolated init order (`annibale_input.c`, `annibale_audio.c`, `annibale_battery.c`, `annibale_goodix.c`, `annibale_ufs.c`):
    - On `dodge`: share opt-in SM8750 clock/thermal control, use OnePlus-only camera identification and radio paths.
   - On `dodge`: run `adreno8_init()` synchronously first, then `annibale_buttons_init()`, then `dodge_synaptics_init()` (so GPU power bring-up precedes S3910 touch).
4. Synaptics S3910 touch driver (`dodge_synaptics.c` + `04-bsd%conf%files.patch`):
   - Copy `kernel/files/bsd/dev/dodge/dodge_synaptics.c` and register in `bsd/conf/files`.
5. OnePlus 13 buttons (`annibale_buttons.c`):
   - Swap volume-up (PON RESIN 0x40) and volume-down (PM8550 SID1 GPIO6 0x18d active-low) on `dodge`.
   - Split observer reads to <= 4 bytes on `dodge`; require exact PPID and EE0 owner; map 4 MiB chnls window and configure missing GPIO6 input/pull-up/enable via opcode 0 if needed.
6. Display (`MiniIOMobileFramebuffer.cpp`, `MiniFramebufferFlip.inc`, `MiniFramebufferUserClient.inc`):
   - On `dodge`: inherit native GOP geometry. An explicit fb_flip can opt into guarded native scanout without K90 scaling, dimming or panel commands.
7. Resident RAM boot: opt-in zone VA sizing, allocator failure codes and an out-of-memory return for signature storage.
8. Preserve 39-bit GPU addresses during TLB invalidation, serialize health checks and retain fault/recovery evidence.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path
import patch_dodge_perf
from patch_dodge_radio import patch_radio
from patch_dodge_power import patch_power
from patch_dodge_sound import patch_sound


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    n = text.count(old)
    if n != 1:
        raise RuntimeError(f"{path}: expected 1 match, found {n}:\n{old[:240]}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def patch_ramboot_memory(kdir: Path, repo_root: Path) -> None:
    # Apply after the K90 zalloc change. The file/GPU drivers are overlaid
    # from xnu/files after the Apple patches, so edit those sources directly.
    patches = kdir / "xnu26" / "patches"
    names = ("dodge-ramboot-memory.patch", "dodge-process-exits.patch", "dodge-ui-placement.patch",
             "dodge-page-lead.patch")
    for name in names:
        source = repo_root / "kernel" / "patches" / name
        (patches / name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    last = "90-bsd%netinet%raw_ip.c.patch\n"
    replace_once(patches / "series", last, last + "".join(n + "\n" for n in names))

    bsd = kdir / "xnu" / "files" / "bsd"
    vm = bsd.parent / "osfmk/vm"
    vm.mkdir(parents=True, exist_ok=True)
    for name in ("dodge_wire.h", "dodge_wire.inc"):
        shutil.copy2(repo_root / "kernel/files/osfmk/vm" / name, vm / name)
    shutil.copy2(vm / "dodge_wire.h", bsd.parent / "iokit/Kernel/dodge_wire.h")
    shutil.copy2(repo_root / "kernel/files/bsd/dev/adreno8/dodge_perf.h", vm / "dodge_perf.h")
    replace_once(
        bsd / "miscfs" / "ramfs" / "ramfs.c",
        """\treturn kmem_alloc(kernel_map, &addr, PAGE_SIZE, flags, VM_KERN_MEMORY_FILE) == KERN_SUCCESS ?
\t       (void *)addr : NULL;""",
        """\tkern_return_t kr = kmem_alloc(kernel_map, &addr, PAGE_SIZE, flags, VM_KERN_MEMORY_FILE);
\tif (kr != KERN_SUCCESS) {
\t\t/* Don't log from the non-blocking page-out path. */
\t\tstatic bool reported;
\t\tif (wait && !__atomic_exchange_n(&reported, true, __ATOMIC_RELAXED)) {
\t\t\tprintf("ramfs: file page allocation failed, kr=%d\\n", kr);
\t\t}
\t\treturn NULL;
\t}
\treturn (void *)addr;""",
    )
    replace_once(
        bsd / "dev" / "adreno8" / "adreno8_smmu.c",
        """\tif (kmem_alloc(kernel_map, &t->table, PAGE_SIZE, KMA_KOBJECT | KMA_ZERO | KMA_DATA,
\t    VM_KERN_MEMORY_IOKIT) != KERN_SUCCESS) {
\t\tprintf("adreno8: %u: page-table allocation failed\\n", adreno8_step);""",
        """\tkern_return_t kr = kmem_alloc(kernel_map, &t->table, PAGE_SIZE, KMA_KOBJECT | KMA_ZERO | KMA_DATA,
\t    VM_KERN_MEMORY_IOKIT);
\tif (kr != KERN_SUCCESS) {
\t\tprintf("adreno8: %u: page-table allocation failed, kr=%d\\n", adreno8_step, kr);""",
    )


def patch_ath12k_quiet(kdir: Path) -> None:
    # A link that hands the driver a frame with an MCS its rate table does not have makes it warn,
    # and on this card it warns thousands of times a second: 12,651 of the loader log's 18,143 lines
    # were that one warning, which pushes everything else -- audio, video, the guest's own messages --
    # out of the window before it can be read. Each distinct message is said three times, then every
    # thousandth, so a new problem is still seen and a storm is still counted.
    replace_once(
        kdir / "wifi" / "lx" / "ath12k" / "lx_pci.c",
        """void
__ath12k_warn(struct device *dev, const char *format, ...)
{
\tva_list list;

\tva_start(list, format);
\tdriver_says(" WARNS", format, list, true);
\tva_end(list);
}""",
        """void
__ath12k_warn(struct device *dev, const char *format, ...)
{
\tstruct seen {
\t\tconst char *format;
\t\tunsigned count;
\t};
\tstatic struct seen seen[8];
\tstatic unsigned taken;
\tstruct seen *entry = NULL;
\tunsigned i;
\tva_list list;

\tfor (i = 0; i < taken; i++) {
\t\tif (seen[i].format == format) {
\t\t\tentry = &seen[i];
\t\t\tbreak;
\t\t}
\t}
\tif (entry == NULL && taken < sizeof(seen) / sizeof(seen[0])) {
\t\tentry = &seen[taken++];
\t\tentry->format = format;
\t\tentry->count = 0;
\t}
\tif (entry != NULL) {
\t\tentry->count++;
\t\tif (entry->count > 3 && entry->count % 1000 != 0) {
\t\t\treturn;
\t\t}
\t}
\tva_start(list, format);
\tdriver_says(" WARNS", format, list, true);
\tva_end(list);
}""",
    )


def patch_gpu_runtime(xfiles: Path, repo_root: Path) -> None:
    gpu = xfiles / "bsd" / "dev" / "adreno8"
    cpp = xfiles / "iokit" / "Kernel" / "AnnibaleGPU.cpp"
    memory = cpp.with_name("AnnibaleGPUMemory.inc")

    # First fit in the original external window. Only the order of reading
    # occupied page-table entries changes; the guard is part of span.
    smmu = gpu / "adreno8_smmu.c"
    span = repo_root / "kernel/files/bsd/dev/adreno8/dodge_bo_span.inc"
    replace_once(smmu, "bool\nadreno8_space_find_range(",
                 "extern bool platform_is_dodge(void);\n" + span.read_text("utf-8") +
                 "\nbool\nadreno8_space_find_range(")
    replace_once(smmu, "\tcandidate = (start + alignment - 1) & ~(alignment - 1);",
                 """\tif (space == &adreno8_gpu_space && start >= ADRENO8_GPU_BO_START &&
\t    end <= ADRENO8_GPU_BO_END && !(start & SMMU_GRANULE_MASK) &&
\t    alignment == SMMU_GRANULE && size >= (2ull << 20) && platform_is_dodge())
\t\treturn dodge_bo_span(space, start, end, size, address);
\tcandidate = (start + alignment - 1) & ~(alignment - 1);""")

    # SMMU_GRANULE is 4096u. Complementing its mask in 32 bits truncated
    # *both* ends of small invalidations, but all external BOs start >= 4 GiB.
    # Large updates already use a whole-ASID flush. Keep the range path and
    # the same page permissions, including the read-only guard after each BO.
    replace_once(
        gpu / "adreno8_smmu.c",
        """\tuint64_t start = va & ~SMMU_GRANULE_MASK;
\tuint64_t end = (va + size + SMMU_GRANULE - 1) & ~SMMU_GRANULE_MASK;""",
        """\tif (va >= SMMU_VA_LIMIT || size > SMMU_VA_LIMIT - va) return false;
\tconst uint64_t page_mask = ~(uint64_t)SMMU_GRANULE_MASK;
\tuint64_t start = va & page_mask;
\tuint64_t end = (va + size + SMMU_GRANULE_MASK) & page_mask;""",
    )

    # A health check consumes firmware messages. It cannot run in parallel
    # with a submission, a frequency vote or another wait on the GPU lock.
    replace_once(
        cpp,
        """\tbool stopped = !annibale_gpu_ready();

\tif (gGPULock != NULL) {
\t\tIOLockLock(gGPULock);
\t\tstopped = stopped || gGPUReported;
\t\tIOLockUnlock(gGPULock);
\t}
\treturn stopped;""",
        """\tif (gGPULock == NULL) return true;
\tIOLockLock(gGPULock);
\tbool stopped = gGPUReported || !annibale_gpu_ready();
\tIOLockUnlock(gGPULock);
\treturn stopped;""",
    )

    # gpuWait can recover a fault it witnesses. If a health check elsewhere
    # closed BO admission first, the next client never got as far as gpuWait.
    # Distinguish that case from unmap, ownership, TLB and shutdown failures.
    bo = gpu / "adreno8_bo.c"
    run = repo_root / "kernel/files/bsd/dev/adreno8/dodge_bo_run.inc"
    declaration = "bool adreno8_bo_map_run(uint64_t address, uint64_t phys, uint64_t size, bool read_only);"
    replace_once(gpu / "adreno8_bo_private.h", "bool adreno8_bo_commit(void);",
                 declaration + "\nbool adreno8_bo_commit(void);")
    replace_once(cpp, "bool annibale_gpu_mapped(void);", declaration + "\nbool annibale_gpu_mapped(void);")
    replace_once(bo, "bool\nadreno8_bo_commit(void)",
                 run.read_text("utf-8") + "\nbool\nadreno8_bo_commit(void)")
    replace_once(
        gpu / "adreno8_bo_private.h",
        "bool adreno8_bo_reset_for_recovery(void);",
        "bool adreno8_bo_reset_for_recovery(void);\nbool adreno8_bo_health_retry_pending(void);",
    )
    replace_once(
        gpu / "adreno8_private.h",
        "extern bool adreno8_gpu_recover_enabled;",
        "extern bool adreno8_gpu_recover_enabled;\nextern bool adreno8_init_done;",
    )
    replace_once(
        bo,
        "void\nadreno8_bo_stop(void)\n{\n\tbo_state = BO_FAILED;",
        """static bool health_retry;

bool
adreno8_bo_health_retry_pending(void)
{
\treturn bo_state == BO_FAILED && health_retry && adreno8_gpu_recover_enabled;
}

void
adreno8_bo_stop(void)
{
\thealth_retry = false;
\tbo_state = BO_FAILED;""",
    )
    replace_once(
        bo,
        """\t    !adreno8_hwsched_ready() || !adreno8_hfi_poll() || adreno8_gpu_faulted())
\t\treturn bo_fail("health check");""",
        """\t    !adreno8_hwsched_ready() || !adreno8_hfi_poll() || adreno8_gpu_faulted()) {
\t\tbo_fail("health check");
\t\thealth_retry = adreno8_init_done && adreno8_gpu_recover_enabled;
\t\treturn false;
\t}""",
    )
    replace_once(bo, "\tbo_checked = 0;\n\tbo_state = BO_ENABLED;",
                 "\thealth_retry = false;\n\tbo_checked = 0;\n\tbo_state = BO_ENABLED;")
    replace_once(
        cpp,
        "bool annibale_gpu_recover(void);",
        "bool annibale_gpu_recover(void);\nbool adreno8_bo_health_retry_pending(void);\n"
        "int adreno8_say(const char *format, ...);",
    )
    replace_once(
        cpp,
        "bool\nAnnibaleGPUUserClient::start(IOService * provider)",
        """/* gGPULock held. Only a failed health check, before touching a mapping.
 * Never retry a failed unmap, ownership check or old submission here. */
static bool
dodgeRecoverAtBoundary(void)
{
\tif (gGPUReported || !platform_is_dodge()) return false;
\tif (annibale_gpu_accepting()) return true; /* another waiter already recovered */
\tif (!adreno8_bo_health_retry_pending()) return false;
\tbool ready = annibale_gpu_recover();
\tadreno8_say("dodge: GPU allocation recovery %s\\n", ready ? "completed" : "failed");
\treturn ready;
}

bool
AnnibaleGPUUserClient::start(IOService * provider)""",
    )
    replace_once(cpp, "\tbool available = !gGPUReported && annibale_gpu_ready();",
                 "\tbool available = !gGPUReported && (annibale_gpu_ready() || dodgeRecoverAtBoundary());")
    replace_once(
        cpp,
        """\t * behind whatever held it. gGPUReported and the backend's state both move one way only --
\t * once stopped, nothing is started again in this run -- so a stale read at worst lets a""",
        """\t * behind whatever held it. A failed health check can now recover under the lock
\t * at an allocation boundary. A stale read at worst lets a""",
    )
    replace_once(
        cpp,
        """\tif (selector != kAnnibaleShow &&
\t    (gGPULock == NULL || __atomic_load_n(&gGPUReported, __ATOMIC_RELAXED) || !annibale_gpu_accepting())) {
\t\treturn kIOReturnNotReady;
\t}""",
        """\tif (selector != kAnnibaleShow) {
\t\tif (gGPULock == NULL || __atomic_load_n(&gGPUReported, __ATOMIC_RELAXED)) {
\t\t\treturn kIOReturnNotReady;
\t\t}
\t\tif (!annibale_gpu_accepting()) {
\t\t\tif (selector != kMsmGemNew && selector != kAnnibaleSurface && selector != kAnnibaleMemory) {
\t\t\t\treturn kIOReturnNotReady;
\t\t\t}
\t\t\tIOLockLock(gGPULock);
\t\t\tbool ready = dodgeRecoverAtBoundary();
\t\t\tIOLockUnlock(gGPULock);
\t\t\tif (!ready) return kIOReturnNotReady;
\t\t}
\t}""",
    )

    # Client teardown may be the first observer of a failed health check.
    # Recover before taking the retirement snapshot or beginning an unmap.
    # Once an unmap has actually failed, keep the descriptor and stop.
    replace_once(
        memory,
        """\tuint32_t last = annibale_gpu_ready() ? annibale_gpu_last() : 0;
\tbool busy = gGPUReported || !annibale_gpu_ready() || (last != 0 && !annibale_gpu_done(last));""",
        """\tbool ready = !gGPUReported && (annibale_gpu_ready() || dodgeRecoverAtBoundary());
\tuint32_t last = ready ? annibale_gpu_last() : 0;
\tbool busy = !ready || (last != 0 && !annibale_gpu_done(last));""",
    )
    replace_once(
        memory,
        "\tif (gGPUReported || !annibale_gpu_ready() || !annibale_gpu_unmap(address, size)) {",
        """\tif (gGPUReported || (!annibale_gpu_ready() && !dodgeRecoverAtBoundary()) ||
\t    !annibale_gpu_unmap(address, size)) {
\t\tif (!gGPUReported) adreno8_say("dodge: GPU terminal: release %#llx+%#llx failed\\n", address, size);""",
    )
    replace_once(
        memory,
        "\t\t} else if (busy || !gpuReleaseMapping(b->address, b->size)) {",
        """\t\t} else if (busy || !gpuReleaseMapping(b->address, b->size)) {
\t\t\tif (!gGPUReported) adreno8_say("dodge: GPU terminal: pending queue full, last %u\\n", last);""",
    )
    replace_once(
        cpp.with_name("AnnibaleGPUSubmit.inc"),
        "\tif (request->fence == 0 && !slotIsolated) {",
        """\tif (request->fence == 0 && !slotIsolated) {
\t\tif (!gGPUReported) adreno8_say("dodge: GPU terminal: no fence after recovery\\n");""",
    )
    patch_display_memory(memory)
    patch_runtime_diagnostics(xfiles, repo_root)


def patch_display_memory(memory: Path) -> None:
    # On PJZ110 md0 occupies over 10 GiB. Limit idle reuse, never live
    # buffers. Mesa hands large targets back without its own 3-second cache.
    replace_once(
        memory,
        "#define GPU_KEPT_BYTES          (256ull << 20)",
        """#define GPU_KEPT_BYTES          (256ull << 20)
#define DODGE_LARGE_TARGET     (8ull << 20)
extern "C" uint32_t memorystatus_get_available_page_count(void);

static uint64_t
dodgeKeptBudget(bool displayClient, uint64_t retired = 0)
{
\tif (!platform_is_dodge()) return GPU_KEPT_BYTES;
\tuint64_t available = (uint64_t)memorystatus_get_available_page_count() * PAGE_SIZE;
\t/* A return is already wired. Counting only free pages penalizes
\t * the pool for its own reclaimable pages: R52 evicted 273 buffers
\t * in five seconds. Count this client's retired bytes once, only
\t * when the system still has at least 1 GiB available without them.
\t * Give at most half that surplus to the 160 MiB base, in 16 MiB
\t * steps. No extra live buffers, changes to the 64 MiB per-object
\t * limit or credit for outstanding fences. */
\tif (displayClient && available >= (1024ull << 20)) {
\t\tuint64_t steps = (available - (1024ull << 20) + retired) >> 25;
\t\treturn steps >= 16 ? (416ull << 20) : (160ull << 20) + (steps << 24);
\t}
\tif (dodge_return_trial && displayClient && available > (768ull << 20) && retired)
\t\treturn dodge_return_window(available, retired);
\tif (available < (384ull << 20)) return 0;
\treturn available < (512ull << 20) ? (48ull << 20) : (96ull << 20);
}

/* R12: backboardd alternates 37470208 and 37650432 byte targets. The
 * smaller one cannot satisfy the next request. Round only on a miss;
 * the original request, IOSurface layout and mapping flags stay intact.
 * At most 1/16 extra, never beyond the largest 36 MiB bucket. */
static uint64_t
dodgeTargetCapacity(uint64_t bytes, bool displayClient)
{
\tif (!displayClient || !gGPUKeep || bytes < DODGE_LARGE_TARGET ||
\t    bytes > (36ull << 20) || dodgeKeptBudget(true) < (160ull << 20)) return bytes;
\t/* Full native floating-point attachments vary around 35 MiB. */
\tuint64_t step = bytes < (16ull << 20) ? 512ull << 10 :
\t    bytes < (32ull << 20) ? 1ull << 20 : 2ull << 20;
\treturn (bytes + step - 1) & ~(step - 1);
}

/* In a blur sweep, smaller targets come back just before the next
 * upswing. Evicting by age alone drops the only backing large enough
 * for the return trip. Group sizes within the existing 25% fit test.
 * These are eviction preferences, never allocation or match rules. */
static unsigned
dodgeTargetBand(uint64_t size)
{
\treturn dodge_target_band(size);
}

/* Display-only counters, protected by gGPULock. */
static struct {
\tuint32_t hits, made, rounded, exact_retry, retired_checks, retired_hits;
\tuint32_t hit_band[8], new_band[8], redirected, low_budget, ordinary;
\tuint32_t widened;
\tuint64_t widened_bytes;
\tuint32_t tapered, clipped;
\tuint64_t extra_retained;
\tuint64_t extra, slowest, making, allocated, peak_budget;
} dodgeTargets;

/* A static stock of sizes can displace the active working set. R85
 * requested just two bands on the Home drag but preserved launch-time
 * scratch sizes until expiry. Only protect a recently requested band
 * during a real multi-size sweep, local to this client. */
static bool
dodgeTargetSweep(const uint64_t *last, unsigned victimBand, uint64_t now)
{
\tuint64_t age;
\tnanoseconds_to_absolutetime(2ULL * NSEC_PER_SEC, &age);
\tunsigned recent = 0;
\tfor (unsigned i = 0; i < 7; i++) {
\t\tif (last[i] && last[i] <= now && now - last[i] <= age) recent++;
\t\telse if (i == victimBand) return false;
\t}
\treturn victimBand < 7 && recent >= 4;
}

/* Prefer evicting a redundant capacity, oldest first. Keep up to
 * two of the largest members per band while there is room. The seven
 * maxima total 145.5 MiB. The caller still enforces all byte, entry
 * and teardown limits and always has the original victim as fallback. */
static gpu_kept *
dodgeRedundantTarget(gpu_kept *pool, uint32_t flags, uint64_t budget)
{
\tgpu_kept *best[7][2] = {};
\tgpu_kept *oldest = NULL;
\tunsigned copies = budget >= (320ull << 20) ? 2 : 1;
\tfor (unsigned i = 0; i < GPU_KEPT; i++) {
\t\tgpu_kept *k = &pool[i];
\t\tif (!k->memory || k->flags != flags) continue;
\t\tunsigned band = dodgeTargetBand(k->size);
\t\tif (band >= 7) continue;
\t\tfor (unsigned n = 0; k && n < copies; n++) {
\t\t\tgpu_kept *prior = best[band][n];
\t\t\tif (!prior || k->size > prior->size || (k->size == prior->size && k->since > prior->since)) {
\t\t\t\tbest[band][n] = k;
\t\t\t\tk = prior;
\t\t\t}
\t\t}
\t\tif (k && (!oldest || k->since < oldest->since)) oldest = k;
\t}
\treturn oldest;
}

static void
dodgeTargetReport(void)
{
\tif (!dodgeTargets.made && !dodgeTargets.hits) return;
\tuint64_t ns;
\tabsolutetime_to_nanoseconds(dodgeTargets.slowest, &ns);
\tIOLog("dodge: display targets >=8 MiB: %u hits %u made %u rounded %u exact retries "
\t    "%llu KiB padding allocated, slowest %llu us\\n", dodgeTargets.hits, dodgeTargets.made,
\t    dodgeTargets.rounded, dodgeTargets.exact_retry, (unsigned long long)(dodgeTargets.extra >> 10),
\t    (unsigned long long)(ns / 1000));
\tabsolutetime_to_nanoseconds(dodgeTargets.making, &ns);
\tIOLog("dodge: target churn %llu MiB created in %llu us, peak return budget %llu MiB\\n",
\t    (unsigned long long)(dodgeTargets.allocated >> 20), (unsigned long long)(ns / 1000),
\t    (unsigned long long)(dodgeTargets.peak_budget >> 20));
\tconst uint32_t *h = dodgeTargets.hit_band, *m = dodgeTargets.new_band;
\tIOLog("dodge: target bands hits %u/%u/%u/%u/%u/%u/%u/%u new %u/%u/%u/%u/%u/%u/%u/%u "
\t    "redirected %u low budget %u ordinary age %u\\n", h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7],
\t    m[0], m[1], m[2], m[3], m[4], m[5], m[6], m[7], dodgeTargets.redirected, dodgeTargets.low_budget,
\t    dodgeTargets.ordinary);
\tif (dodgeTargets.retired_checks)
\t\tIOLog("dodge: retired targets %u taken of %u matches\\n",
\t\t    dodgeTargets.retired_hits, dodgeTargets.retired_checks);
\tif (dodge_target_trial)
\t\tIOLog("dodge: target capacity v1 %u %llu\\n", dodgeTargets.widened,
\t\t    (unsigned long long)dodgeTargets.widened_bytes);
\tif (dodge_native_trial)
\t\tIOLog("dodge: native fit v1 %u %llu %u %u\\n", dodgeTargets.widened,
\t\t    (unsigned long long)dodgeTargets.widened_bytes, h[6], m[6]);
\tif (dodge_return_trial)
\t\tIOLog("dodge: return window v1 %u %u %llu\\n", dodgeTargets.tapered, dodgeTargets.clipped,
\t\t    (unsigned long long)dodgeTargets.extra_retained);
\tdodgeTargets = {};
}""",
    )
    replace_once(memory, "\tif (gGPUKeep == 0 || size > GPU_KEPT_BYTES / 4 ||",
                 """\tuint64_t budget = dodgeKeptBudget(fDodgeDisplayClient, fKeptBytes + size);
\tif (fDodgeDisplayClient && budget > dodgeTargets.peak_budget) dodgeTargets.peak_budget = budget;
\tif (dodge_return_trial && fDodgeDisplayClient && budget > (96ull << 20) &&
\t    budget < (160ull << 20) + (((fKeptBytes + size) >> 25) << 24)) {
\t\tdodgeTargets.tapered++;
\t\tdodgeTargets.clipped += fKeptBytes + size > budget;
\t\tuint64_t credit = budget - (96ull << 20);
\t\tif (credit > dodgeTargets.extra_retained) dodgeTargets.extra_retained = credit;
\t}
\tif (gGPUKeep == 0 || size > budget || size > GPU_KEPT_BYTES / 4 ||""")
    replace_once(memory, "\t\tif (place != NULL && fKeptBytes + size <= GPU_KEPT_BYTES) {",
                 "\t\tif (place != NULL && fKeptBytes + size <= budget) {")
    replace_once(memory, "\t\tvictim = victim != NULL ? victim : oldest;",
                 """\t\tvictim = victim != NULL ? victim : oldest;
\t\tif (fDodgeDisplayClient && place && size >= DODGE_LARGE_TARGET) {
\t\t\tif (budget < (160ull << 20)) {
\t\t\t\tdodgeTargets.low_budget++;
\t\t\t} else if (victim && victim->flags == flags && dodgeTargetBand(victim->size) < 7 &&
\t\t\t    dodgeTargetBand(size) < 7) {
\t\t\t\tif (dodgeTargetSweep(fDodgeDemand, dodgeTargetBand(victim->size), mach_absolute_time())) {
\t\t\t\t\tgpu_kept *extra = dodgeRedundantTarget(fKept, flags, budget);
\t\t\t\t\tif (extra && extra != victim) {
\t\t\t\t\t\tvictim = extra;
\t\t\t\t\t\tdodgeTargets.redirected++;
\t\t\t\t\t}
\t\t\t\t} else {
\t\t\t\t\tdodgeTargets.ordinary++;
\t\t\t\t}
\t\t\t}
\t\t}""")
    replace_once(
        memory,
        "\tstruct gpu_kept * found = NULL;\n\tuint64_t old;",
        """\tif (fDodgeDisplayClient && size >= DODGE_LARGE_TARGET) {
\t\tunsigned band = dodgeTargetBand(size);
\t\tif (band < 7) fDodgeDemand[band] = mach_absolute_time();
\t}
\t/* A reap can evict the matching idle target we are about to use.
\t * Keep the normal expiry, best-fit selection and flag checks below. */
\tgpu_kept retired = {};
\tuint32_t retired_index = fLeftCount;
\tif (size >= DODGE_LARGE_TARGET && fLeftCount && platform_is_dodge()) {
\t\tbool cached = false;
\t\tuint64_t lifetime;
\t\tnanoseconds_to_absolutetime(GPU_KEPT_SECONDS * NSEC_PER_SEC, &lifetime);
\t\tfor (uint32_t i = 0; i < GPU_KEPT; i++) {
\t\t\tconst gpu_kept *k = &fKept[i];
\t\t\tif (k->memory && k->flags == request->flags && k->size >= size && k->size - size <= size / 4 &&
\t\t\t    (began <= k->since || began - k->since <= lifetime)) {
\t\t\t\tcached = true;
\t\t\t\tbreak;
\t\t\t}
\t\t}
\t\t/* With no idle budget reap() would immediately unmap even an
\t\t * exact ready match. Otherwise keep the existing cache policy. */
\t\tif (!cached && fDodgeDisplayClient && gGPUKeep && fBufferCount < GPU_BUFFERS &&
\t\t    !dodgeKeptBudget(false)) {
\t\t\tretired_index = dodgeRetiredCandidate(fLeft, fLeftCount, size, request->flags);
\t\t\tif (retired_index < fLeftCount) {
\t\t\t\tconst gpu_left &entry = fLeft[retired_index];
\t\t\t\tdodgeTargets.retired_checks++;
\t\t\t\tif (OSDynamicCast(IOBufferMemoryDescriptor, entry.memory) &&
\t\t\t\t    annibale_gpu_done(entry.fence))
\t\t\t\t\tretired = {entry.memory, entry.address, entry.size, began, entry.flags};
\t\t\t}
\t\t}
\t\tif (!cached && !retired.memory) reap(&garbage, GPU_REAP_SUBMIT_BUDGET);
\t\tif (gGPUReported || !annibale_gpu_ready()) {
\t\t\tioUnlock(io, acq);
\t\t\tgpuGarbageFlush(&garbage);
\t\t\treturn kIOReturnNotReady;
\t\t}
\t}
\tstruct gpu_kept * found = retired.memory ? &retired : NULL;
\tuint64_t old;""",
    )
    selector = Path(__file__).resolve().parents[1] / 'kernel/files/iokit/Kernel/DodgeRetiredTarget.inc'
    replace_once(memory, '/* With the lock held, the GPU done with the buffer:',
                 selector.read_text('utf-8') + '\n/* With the lock held, the GPU done with the buffer:')
    replace_once(memory, '\tfor (uint32_t i = 0; i < GPU_KEPT; i++) {\n\t\tstruct gpu_kept * k = &fKept[i];\n\n\t\tif (k->memory != NULL && began - k->since',
                 '\tfor (uint32_t i = 0; !retired.memory && i < GPU_KEPT; i++) {\n\t\tstruct gpu_kept * k = &fKept[i];\n\n\t\tif (k->memory != NULL && began - k->since')
    replace_once(memory, '\t\t\tfound->memory = NULL;\n\t\t\tfKeptBytes -= found->size;',
                 """\t\t\tif (found == &retired) {
\t\t\t\t/* Same critical section as selection; no wait or
\t\t\t\t * unlock between validation and ownership transfer. */
\t\t\t\tfLeft[retired_index] = fLeft[--fLeftCount];
\t\t\t\tdodgeTargets.retired_hits++;
\t\t\t} else {
\t\t\t\tfound->memory = NULL;
\t\t\t\tfKeptBytes -= found->size;
\t\t\t}""")
    # A concurrent return, or the reap above, can be newer than this
    # request. Unsigned subtraction would expire the very entry we want.
    replace_once(memory, "k->memory != NULL && began - k->since > old && expired < GPU_EXPIRE_BUDGET",
                 "k->memory != NULL && began > k->since && began - k->since > old && expired < GPU_EXPIRE_BUDGET")
    replace_once(memory, "\t\t\tgGPUStat.given_again++;",
                 """\t\t\tgGPUStat.given_again++;
\t\t\tif (fDodgeDisplayClient && size >= DODGE_LARGE_TARGET) {
\t\t\t\tdodgeTargets.hits++;
\t\t\t\tdodgeTargets.hit_band[dodgeTargetBand(size)]++;
\t\t\t}""")
    # Only after a cache miss, before the old allocation path drops
    # gGPULock and flushes garbage. Do not wait on in-flight work or move
    # an object into another client. Drop at most one bounded batch.
    replace_once(
        memory,
        """\tioUnlock(io, acq);
\tgpuGarbageFlush(&garbage);
\t/*
\t * Memory of the buffer's own""",
        """\tif (size >= DODGE_LARGE_TARGET && dodgeKeptBudget(false) < (96ull << 20)) {
\t\tuint64_t trimmed = 0;
\t\tfor (unsigned i = 0; i < GPU_CLIENTS && trimmed < size; i++) {
\t\t\tAnnibaleGPUUserClient *c = gGPUClients[i];
\t\t\tif (!c || !c->fKeptBytes) continue;
\t\t\tfor (unsigned j = 0; j < GPU_KEPT && trimmed < size &&
\t\t\t    garbage.memory_count < GPU_GARBAGE_CAP; j++) {
\t\t\t\tstruct gpu_kept *k = &c->fKept[j];
\t\t\t\tif (!k->memory || k->size < DODGE_LARGE_TARGET) continue;
\t\t\t\tuint64_t bytes = k->size;
\t\t\t\tif (!c->dropKept(k, &garbage)) {
\t\t\t\t\tioUnlock(io, acq);
\t\t\t\t\tgpuGarbageFlush(&garbage);
\t\t\t\t\treturn kIOReturnNotReady;
\t\t\t\t}
\t\t\t\ttrimmed += bytes;
\t\t\t}
\t\t}
\t}
\tconst uint64_t liveAtMiss = fBufferBytes;
\tioUnlock(io, acq);
\tgpuGarbageFlush(&garbage);
\tbool timeWire = gpu_log && fDodgeDisplayClient && size >= DODGE_LARGE_TARGET;
\tuint64_t cleared = timeWire ? mach_absolute_time() : 0, created = 0, charged = 0, pinned = 0;
\tdodge_paging paging = {};
\t/*
\t * Memory of the buffer's own""",
    )
    # Try the original page-aligned request if the larger backing cannot
    # be wired. The retry happens before any GPU address is reserved.
    replace_once(
        memory,
        """\tmemory = IOBufferMemoryDescriptor::inTaskWithOptions(TASK_NULL, kIODirectionInOut | kIOMemoryPageable |
\t    kIOMemoryPurgeable | (gGPUCached ? 0 : kIOMapWriteCombineCache), (vm_size_t) size, PAGE_SIZE);
\tIOReturn wired = memory != NULL ? kIOReturnSuccess : kIOReturnNoMemory, owned = kIOReturnSuccess;

\tif (memory != NULL) {
\t\towned = memory->setOwnership(fTask, kIOMemoryLedgerTagGraphics, VM_LEDGER_FLAG_FROM_KERNEL);
\t\twired = memory->prepare();
\t}""",
        """\tconst uint64_t requested = size;
\tconst uint64_t ordinary = dodgeTargetCapacity(requested, fDodgeDisplayClient);
\tuint64_t capacity = ordinary;
\tif (fDodgeDisplayClient && gGPUKeep && requested >= DODGE_LARGE_TARGET && requested <= (36ull << 20)) {
\t\tif (dodge_target_trial)
\t\t\tcapacity = dodge_sweep_capacity(requested, ordinary, liveAtMiss, dodgeKeptBudget(true));
\t\telse if (dodge_native_trial && requested >= (32ull << 20) && ordinary < (36ull << 20))
\t\t\tcapacity = dodge_native_capacity(requested, ordinary, liveAtMiss, dodgeKeptBudget(true));
\t}
\tsize = capacity;
\tIOReturn wired, owned;
\tfor (;;) {
\t\tmemory = IOBufferMemoryDescriptor::inTaskWithOptions(TASK_NULL, kIODirectionInOut | kIOMemoryPageable |
\t\t    kIOMemoryPurgeable | (gGPUCached ? 0 : kIOMapWriteCombineCache), (vm_size_t) size, PAGE_SIZE);
\t\towned = kIOReturnSuccess;
\t\twired = kIOReturnNoMemory;
\t\tif (memory != NULL) {
\t\t\tif (timeWire) created = mach_absolute_time();
\t\t\towned = memory->setOwnership(fTask, kIOMemoryLedgerTagGraphics, VM_LEDGER_FLAG_FROM_KERNEL);
\t\t\tunsigned slot = timeWire ? dodge_wire_enter(&paging) : 0;
\t\t\tif (timeWire) charged = mach_absolute_time();
\t\t\tuint64_t startCPU = slot ? thread_get_runtime_self() : 0;
\t\t\twired = memory->prepare();
\t\t\tif (slot) paging.cpu = thread_get_runtime_self() - startCPU;
\t\t\tif (timeWire) pinned = mach_absolute_time();
\t\t\tif (slot) dodge_wire_leave(slot, &paging);
\t\t}
\t\tif (size == requested || wired == kIOReturnSuccess) break;
\t\tOSSafeReleaseNULL(memory);
\t\tpaging = {};
\t\tsize = requested;
\t}""",
    )
    replace_once(memory, "\t\tgGPUStat.made++;",
                 """\t\tgGPUStat.made++;
\t\tif (fDodgeDisplayClient && requested >= DODGE_LARGE_TARGET) {
\t\t\tuint64_t cost = mach_absolute_time() - began;
\t\t\tdodgeTargets.made++;
\t\t\tdodgeTargets.new_band[dodgeTargetBand(requested)]++;
\t\t\tdodgeTargets.rounded += size != requested;
\t\t\tdodgeTargets.exact_retry += size != capacity;
\t\t\tif (size > ordinary) {
\t\t\t\tdodgeTargets.widened++;
\t\t\t\tdodgeTargets.widened_bytes += size - ordinary;
\t\t\t}
\t\t\tdodgeTargets.extra += size - requested;
\t\t\tdodgeTargets.making += cost;
\t\t\tdodgeTargets.allocated += size;
\t\t\tif (cost > dodgeTargets.slowest) dodgeTargets.slowest = cost;
\t\t}""")
    submit = memory.with_name("AnnibaleGPUSubmit.inc")
    replace_once(submit, "\t\tbzero(&gGPUStat, sizeof(gGPUStat));",
                 "\t\tdodgeTargetReport();\n\t\tbzero(&gGPUStat, sizeof(gGPUStat));")
    replace_once(submit, '\t\t    "%u buffers, %llu MB; %u completion interrupts\\n",',
                  '\t\t    "%u buffers, %llu MB; %u completion interrupts; client %d, pending %u, kept %llu MiB, reuse budget %llu MiB\\n",')
    replace_once(submit, "\t\t    fBufferBytes >> 20, annibale_gpu_irqs() - gGPUIrqsSeen);",
                 """\t\t    fBufferBytes >> 20, annibale_gpu_irqs() - gGPUIrqsSeen,
\t\t    fPid, fLeftCount, fKeptBytes >> 20, dodgeKeptBudget(fDodgeDisplayClient, fKeptBytes) >> 20);""")


def patch_frame_trace(xfiles: Path) -> None:
    """Sample shared surface uses under the existing lock, before updating drawn."""
    submit = xfiles / "iokit/Kernel/AnnibaleGPUSubmit.inc"
    # Keep only the first use of slow, private compositor allocations.
    # One small index in the padding before fence; no per-client shadow copy
    # of the 8192-entry buffer table. Allocation, submit and close all hold
    # gGPULock. No addresses or buffer handles leave the kernel.
    cpp = submit.with_name("AnnibaleGPU.cpp")
    memory = submit.with_name("AnnibaleGPUMemory.inc")
    # Attribute the slowest matching allocation to intervals in the same
    # call. Optional stack storage avoids a shared timestamp across unlocks
    # in reclaimSpace. Neither imports nor the reuse path collect marks.
    replace_once(cpp, "struct gpu_garbage;", """#include "dodge_wire.h"
struct gpu_garbage;
struct dodge_map_clock {
\tuint64_t allocated, locked, reserved, filled;
\tuint32_t segments;
\tuint64_t cleared, created, charged, pinned;
\tdodge_paging paging;
};""")
    signature = "uint32_t * handle, IOReturn * error,\n"
    replace_once(cpp, signature + "\t    struct gpu_garbage * garbage = NULL);",
                 signature + "\t    struct gpu_garbage * garbage = NULL, bool bySegment = false, dodge_map_clock *mapClock = NULL);")
    replace_once(memory, signature + "    struct gpu_garbage * garbage)",
                 signature + "    struct gpu_garbage * garbage, bool bySegment, dodge_map_clock *mapClock)")
    replace_once(memory, "\tb->address = address;\n\t/* one entry for each 4 KB",
                 "\tif (mapClock) mapClock->reserved = mach_absolute_time();\n\tb->address = address;\n\t/* one entry for each 4 KB")
    # Only newly created large compositor buffers opt in. Imports, caller
    # memory, smaller buffers and non-dodge devices keep the scalar path.
    replace_once(memory, """\tfor (uint64_t offset = 0; offset < size && mapped; offset += 4096, phys += 4096, length -= 4096) {
\t\tif (length < 4096) {
\t\t\tphys = memory->getPhysicalSegment(from + offset, &length, kIOMemoryMapperNone);
\t\t\tmapped = phys != 0 && (phys & 4095) == 0 && length >= 4096;
\t\t}
\t\tmapped = mapped && annibale_gpu_map(b->address + offset, phys, flags & MSM_BO_GPU_READONLY);
\t}
\tmapped = annibale_gpu_mapped() && mapped;""", """\tuint32_t segments = 0;
\tfor (uint64_t offset = 0; offset < size && mapped;) {
\t\tif (length < 4096) {
\t\t\tphys = memory->getPhysicalSegment(from + offset, &length, kIOMemoryMapperNone);
\t\t\tif (!phys || (phys & 4095) || length < 4096) {
\t\t\t\tmapped = false;
\t\t\t\tbreak;
\t\t\t}
\t\t\tsegments++;
\t\t}
\t\tuint64_t run = length < size - offset ? length : size - offset;
\t\trun = bySegment ? run & ~4095ull : 4096;
\t\tmapped = bySegment ? adreno8_bo_map_run(b->address + offset, phys, run, flags & MSM_BO_GPU_READONLY) :
\t\t    annibale_gpu_map(b->address + offset, phys, flags & MSM_BO_GPU_READONLY);
\t\toffset += run;
\t\tphys += run;
\t\tlength -= run;
\t}
\tif (mapClock) {
\t\tmapClock->filled = mach_absolute_time();
\t\tmapClock->segments = segments;
\t}
\tmapped = annibale_gpu_mapped() && mapped;""")
    replace_once(memory, "\tgGPUStat.locking += mach_absolute_time() - allocated;",
                 """\tuint64_t locked = mach_absolute_time();
\tgGPUStat.locking += locked - allocated;
\tdodge_map_clock marks = {allocated, locked, 0, 0, 0, cleared, created, charged, pinned, paging};
\tbool bySegment = fDodgeDisplayClient && requested >= DODGE_LARGE_TARGET;""")
    replace_once(memory, "\tb = newBuffer(memory, 0, size, request->flags, &request->handle, &error, &garbage);",
                 """\tb = newBuffer(memory, 0, size, request->flags, &request->handle, &error, &garbage,
\t    bySegment, gpu_log && bySegment ? &marks : NULL);""")
    replace_once(cpp, "\tuint32_t                        fence;          /* the last submission",
                 "\tuint16_t                        dodgeSample;\n\tuint32_t                        fence;          /* the last submission")
    replace_once(memory, "/* The descriptor and IOVA remain owned until unmap",
                 """/* Accessed only while holding gGPULock. An overwritten slot
 * loses a sample, never attributes it to another BO. */
static struct {
\tconst gpu_buffer *owner;
\tuint64_t began, made;
\tdodge_map_clock marks;
} dodgeAllocations[256];
static uint32_t dodgeNextAllocation;

/* The descriptor and IOVA remain owned until unmap""")
    # The kept path already zeroes the entire destination handle.
    replace_once(memory, "\t\t\tb = &fBuffers[i];\n\t\t\t*handle = i + 1;",
                 "\t\t\tb = &fBuffers[i];\n\t\t\tb->dodgeSample = 0;\n\t\t\t*handle = i + 1;")
    replace_once(memory, "\t\t\tif (cost > dodgeTargets.slowest) dodgeTargets.slowest = cost;",
                 """\t\t\tif (cost > dodgeTargets.slowest) dodgeTargets.slowest = cost;
\t\t\tif (gpu_log) {
\t\t\t\tuint64_t ns;
\t\t\t\tabsolutetime_to_nanoseconds(cost, &ns);
\t\t\t\tif (ns >= 1000000) {
\t\t\t\t\tuint32_t slot = dodgeNextAllocation++ & 255u;
\t\t\t\t\tdodgeAllocations[slot] = {b, began, began + cost, marks};
\t\t\t\t\tb->dodgeSample = (uint16_t)(slot + 1);
\t\t\t\t}
\t\t\t}""")
    replace_once(submit, "\t\tuint32_t big = 0, all_words = 0;", """\t\tuint32_t big = 0, all_words = 0;
\t\tuint32_t surfaces = 0, recent = 0, outside = 0;
\t\tuint32_t sampled = 0, missed = 0;
\t\tuint64_t longest = 0, first = 0, capacity = 0;
\t\tdodge_map_clock marks = {};""")
    # Inside gpu_log's existing BO walk. A bit means two submits named the
    # same surface object, not necessarily a write followed by a read.
    replace_once(submit, "\t\t\tbig += b != NULL && b->size >= (4u << 20);", """\t\t\tbig += b != NULL && b->size >= (4u << 20);
\t\t\tif (b && b->dodgeSample) {
\t\t\t\tauto &a = dodgeAllocations[b->dodgeSample - 1];
\t\t\t\tb->dodgeSample = 0;
\t\t\t\tif (a.owner == b) {
\t\t\t\t\tsampled++;
\t\t\t\t\tif (a.made - a.began > longest) {
\t\t\t\t\t\tfirst = a.began;
\t\t\t\t\t\tlongest = a.made - first;
\t\t\t\t\t\tcapacity = b->size;
\t\t\t\t\t\tmarks = a.marks;
\t\t\t\t\t}
\t\t\t\t\ta.owner = NULL;
\t\t\t\t} else missed++;
\t\t\t}
\t\t\tif (b && b->surface) {
\t\t\t\tsurfaces++;
\t\t\t\tuint32_t prior = b->surface->drawn;
\t\t\t\tuint32_t distance = request->fence - prior;
\t\t\t\tif (prior && prior < request->fence && distance <= 32 &&
\t\t\t\t    !(request->fence >> 27))
\t\t\t\t\trecent |= 1u << (distance - 1);
\t\t\t\telse if (prior)
\t\t\t\t\toutside++;
\t\t\t}""")
    replace_once(submit, "\t\t    request->nr_bos, big, all_words);", """\t\t    request->nr_bos, big, all_words);
\t\tannibale_tl("dodge: refs %u %u %u %u\\n", request->fence, surfaces, recent, outside);
\t\tif (sampled || missed) {
\t\t\tuint64_t begin_ns, end_ns;
\t\t\tabsolutetime_to_nanoseconds(first, &begin_ns);
\t\t\tabsolutetime_to_nanoseconds(first + longest, &end_ns);
\t\t\tannibale_tl("dodge: scratch %u %u %u %llu %llu %llu\\n", request->fence,
\t\t\t    sampled, missed, (unsigned long long)capacity, (unsigned long long)(begin_ns / 1000),
\t\t\t    (unsigned long long)(end_ns / 1000));
\t\t\tif (sampled && marks.filled) {
\t\t\t\tuint64_t ns[4];
\t\t\t\tabsolutetime_to_nanoseconds(marks.allocated, &ns[0]);
\t\t\t\tabsolutetime_to_nanoseconds(marks.locked, &ns[1]);
\t\t\t\tabsolutetime_to_nanoseconds(marks.reserved, &ns[2]);
\t\t\t\tabsolutetime_to_nanoseconds(marks.filled, &ns[3]);
\t\t\t\tannibale_tl("dodge: map v2 %u %llu %llu %llu %llu %llu %llu %u\\n", request->fence,
\t\t\t\t    (unsigned long long)(begin_ns / 1000), (unsigned long long)(ns[0] / 1000),
\t\t\t\t    (unsigned long long)(ns[1] / 1000), (unsigned long long)(ns[2] / 1000),
\t\t\t\t    (unsigned long long)(ns[3] / 1000), (unsigned long long)(end_ns / 1000), marks.segments);
\t\t\t\tif (marks.cleared) {
\t\t\t\t\tabsolutetime_to_nanoseconds(marks.cleared, &ns[0]);
\t\t\t\t\tabsolutetime_to_nanoseconds(marks.created, &ns[1]);
\t\t\t\t\tabsolutetime_to_nanoseconds(marks.charged, &ns[2]);
\t\t\t\t\tabsolutetime_to_nanoseconds(marks.pinned, &ns[3]);
\t\t\t\t\tannibale_tl("dodge: wire v1 %u %llu %llu %llu %llu %llu\\n", request->fence,
\t\t\t\t\t    (unsigned long long)(begin_ns / 1000), (unsigned long long)(ns[0] / 1000),
\t\t\t\t\t    (unsigned long long)(ns[1] / 1000), (unsigned long long)(ns[2] / 1000),
\t\t\t\t\t    (unsigned long long)(ns[3] / 1000));
\t\t\t\t\tconst dodge_paging &p = marks.paging;
\t\t\t\t\tif (p.target && p.minimum && p.minimum < p.target) {
\t\t\t\t\t\tuint64_t cpu, waited;
\t\t\t\t\t\tabsolutetime_to_nanoseconds(p.cpu, &cpu);
\t\t\t\t\t\tabsolutetime_to_nanoseconds(p.waited, &waited);
\t\t\t\t\t\tannibale_tl("dodge: paging v1 %u %llu %llu %llu %u %llu %u %u %u %u %u\\n",
\t\t\t\t\t\t    request->fence, (unsigned long long)(ns[2] / 1000),
\t\t\t\t\t\t    (unsigned long long)(ns[3] / 1000), (unsigned long long)(cpu / 1000),
\t\t\t\t\t\t    p.calls, (unsigned long long)(waited / 1000), p.before, p.after,
\t\t\t\t\t\t    p.reserved, p.minimum, p.target);
\t\t\t\t\t}
\t\t\t\t}
\t\t\t}
\t\t}""")
    # Bound clock conversion error without changing the legacy boot anchor.
    hfi = xfiles / "bsd/dev/adreno8/adreno8_hfi.c"
    replace_once(hfi, '\t\tannibale_tl("tl: R %u ctx ', '''\t\tif (!(msg[2] & 255u)) {
\t\t\tuint64_t before = mach_absolute_time(), after;
\t\t\tuint32_t hi = adreno8_rd(adreno8_gmu.base + GMU_ALWAYS_ON_HI);
\t\t\tuint32_t lo = adreno8_rd(adreno8_gmu.base + GMU_ALWAYS_ON_LO);
\t\t\tif (hi == adreno8_rd(adreno8_gmu.base + GMU_ALWAYS_ON_HI)) {
\t\t\t\tabsolutetime_to_nanoseconds(mach_absolute_time(), &after);
\t\t\t\tabsolutetime_to_nanoseconds(before, &nanos);
\t\t\t\tannibale_tl("dodge: ao %llu %llu %llu\\n",
\t\t\t\t    (unsigned long long)((((uint64_t)hi << 32) | lo) * 10 / 192),
\t\t\t\t    (unsigned long long)(nanos / 1000), (unsigned long long)(after / 1000));
\t\t\t}
\t\t}
\t\tannibale_tl("tl: R %u ctx ''')


def patch_runtime_diagnostics(xfiles: Path, repo_root: Path) -> None:
    patch_frame_trace(xfiles)
    gpu = xfiles / "bsd" / "dev" / "adreno8"
    dispatch = gpu.parent / "annibale" / "annibale_gpu_dispatch.c"
    iokit = xfiles / "iokit" / "Kernel"
    # Five-second reporting can miss the entire allocation burst which leads
    # to a jetsam. Only sample on the first crossing of each 256 MiB band.
    replace_once(
        iokit / "AnnibaleGPU.cpp", "\tuint64_t                fBufferBytes;",
        """\tuint64_t                fBufferBytes;
\tuint32_t                fDodgePeakBand;
\tuint64_t                fDodgeDemand[7];
\tbool                    fDodgeDisplayClient;
\tvoid noteDodgePeak(void);""",
    )
    replace_once(iokit / "AnnibaleGPU.cpp", "\tfPid = proc_selfpid();",
                 """\tfPid = proc_selfpid();
\tfDodgePeakBand = 1;
\tbzero(fDodgeDemand, sizeof(fDodgeDemand));
\tchar clientName[32] = {};
\tproc_selfname(clientName, sizeof(clientName));
\tfDodgeDisplayClient = platform_is_dodge() && !strcmp(clientName, "backboardd");""")
    memory = iokit / "AnnibaleGPUMemory.inc"
    replace_once(
        memory, "\t\tenlist(false);\n\t\t/* what the client had the GPU do last",
        "\t\tnoteDodgePeak();\n\t\tenlist(false);\n\t\t/* what the client had the GPU do last",
    )
    replace_once(
        iokit / "AnnibaleGPU.cpp", '#include "AnnibaleGPUMemory.inc"',
        """#include "AnnibaleGPUMemory.inc"

/* gGPULock held. Imported mappings are not additional private RAM. */
void
AnnibaleGPUUserClient::noteDodgePeak(void)
{
\tuint32_t band = (uint32_t)(fBufferBytes >> 28);
\tif (band <= fDodgePeakBand || !platform_is_dodge()) return;
\tfDodgePeakBand = band;
\tuint64_t own = 0, surfaces = 0, caller = 0, pending = 0;
\tfor (uint32_t i = 0; i < GPU_BUFFERS; i++) {
\t\tconst gpu_buffer *b = &fBuffers[i];
\t\tif (!b->memory) continue;
\t\tif (b->pooled) own += b->size;
\t\telse if (b->surface) surfaces += b->size;
\t\telse caller += b->size;
\t}
\tfor (uint32_t i = 0; i < fLeftCount; i++) pending += fLeft[i].size;
\tadreno8_say("dodge: GPU peak pid %d MiB own %llu surfaces %llu caller %llu pending %llu kept %llu "
\t    "available %llu at %llu ticks\\n", fPid, own >> 20, surfaces >> 20, caller >> 20,
\t    pending >> 20, fKeptBytes >> 20,
\t    ((uint64_t)memorystatus_get_available_page_count() * PAGE_SIZE) >> 20, mach_absolute_time());
}""",
    )
    replace_once(iokit / "AnnibaleGPUSubmit.inc", "\tseg_book = mach_absolute_time();",
                 "\tnoteDodgePeak();\n\tseg_book = mach_absolute_time();")
    log = repo_root / "kernel" / "files" / "bsd" / "dev" / "adreno8" / "dodge_runtime_log.inc"
    shutil.copy2(log, gpu / log.name)
    replace_once(
        gpu / "adreno8.c", "int\nadreno8_say(const char *format, ...)",
        '#include "dodge_runtime_log.inc"\n\nint\nadreno8_say(const char *format, ...)',
    )
    replace_once(
        gpu / "adreno8.c",
        "\tva_end(list);\n\t/* printf lands in the loader's log through console_write; write the line",
        """\tva_end(list);
\tdodge_record_runtime_event(line);
\t/* printf lands in the loader's log through console_write; write the line""",
    )
    replace_once(
        gpu / "adreno8_bo.c",
        "\tdescribed = true;\n\tfor (uint32_t i = 1; i <= BO_HISTORY; i++) {",
        """\tdescribed = true;
\tconst uint64_t *entry = adreno8_space_entry(&adreno8_gpu_space, fault);
\tuint64_t leaf = entry ? *entry : 0;
\tconst char *kind = !(leaf & 1) ? "unmapped" : leaf == bo_guard_pte ? "guard" :
\t    !(leaf & ADRENO8_PTE_EXTERNAL) ? "internal" : (leaf & (1ULL << 7)) ? "read-only" : "writable";
\tprintf("dodge: GPU leaf %#llx: %s, page offset %#llx, last %u retired %u\\n", fault, kind,
\t    fault & SMMU_GRANULE_MASK, adreno8_context_last(), adreno8_context_retired());
\tfor (uint32_t i = 1; i <= BO_HISTORY; i++) {""",
    )
    replace_once(
        dispatch,
        """\tif (!adreno8_gpu_recover_enabled || recover_busy || recover_terminal) {
\t\treturn annibale_gpu_recover_abort(&recover_terminal);
\t}
\trecover_busy = true;""",
        """\tif (!adreno8_gpu_recover_enabled || recover_busy || recover_terminal) {
\t\tadreno8_say("dodge: GPU recovery refused: enabled %u busy %u terminal %u\\n",
\t\t    adreno8_gpu_recover_enabled, recover_busy, recover_terminal);
\t\treturn annibale_gpu_recover_abort(&recover_terminal);
\t}
\tadreno8_say("dodge: GPU recovery started\\n");
\trecover_busy = true;""",
    )
    replace_once(
        dispatch,
        "\t    !adreno8_memory_reset_for_recovery()) {",
        """\t    !adreno8_memory_reset_for_recovery()) {
\t\tadreno8_say("dodge: GPU recovery failed: preflight or memory reset\\n");""",
    )
    replace_once(
        dispatch,
        """\tif (!adreno8_step_firmware() || !adreno8_step_gmu_start() || !adreno8_step_queues() ||
\t    !adreno8_step_tables() || !adreno8_hwsched_start() || !adreno8_step_gx_power() ||
\t    !adreno8_gpu_memory_verify() || !adreno8_gpu_cp_init() ||
\t    !adreno8_gpu_secure_exit() || !adreno8_gpu_scratch_test() ||
\t    !adreno8_context_rebind_for_recovery() || !adreno8_bo_reset_for_recovery()) {""",
        """\tconst char *stage;
#define DODGE_STEP(fn) ((void)(stage = #fn), fn())
\tif (!DODGE_STEP(adreno8_step_firmware) || !DODGE_STEP(adreno8_step_gmu_start) ||
\t    !DODGE_STEP(adreno8_step_queues) || !DODGE_STEP(adreno8_step_tables) ||
\t    !DODGE_STEP(adreno8_hwsched_start) || !DODGE_STEP(adreno8_step_gx_power) ||
\t    !DODGE_STEP(adreno8_gpu_memory_verify) || !DODGE_STEP(adreno8_gpu_cp_init) ||
\t    !DODGE_STEP(adreno8_gpu_secure_exit) || !DODGE_STEP(adreno8_gpu_scratch_test) ||
\t    !DODGE_STEP(adreno8_context_rebind_for_recovery) || !DODGE_STEP(adreno8_bo_reset_for_recovery)) {
#undef DODGE_STEP
\t\tadreno8_say("dodge: GPU recovery failed: %s\\n", stage);""",
    )
    replace_once(
        xfiles / "osfmk" / "arm64" / "loader_return.c",
        "\tloader_log_linearize();\n\tif (!loader_return_entered) {\n\t\tloader_log_append_msgbuf();",
        """\tloader_log_linearize();
\tif (!loader_return_entered) {
\t\textern const char *dodge_runtime_log_line(unsigned);
\t\tbool header = false;
\t\tfor (unsigned i = 0; ; i++) {
\t\t\tconst char *line = dodge_runtime_log_line(i);
\t\t\tif (line == NULL) break;
\t\t\tif (!*line) continue;
\t\t\tif (!header) loader_log_puts("\\n--- dodge GPU and display records ---\\n");
\t\t\theader = true;
\t\t\tloader_log_puts(line);
\t\t}
\t\tloader_log_append_msgbuf();""",
    )


def patch_ui_surface_layout(iokit: Path, repo_root: Path) -> None:
    """Align newly allocated logical-size images before sizing their backing and plane."""
    surface = iokit / "MiniIOSurface.cpp"
    source = repo_root / "kernel/files/iokit/Kernel/DodgeSurfaceLayout.inc"
    shutil.copy2(source, iokit / source.name)
    anchor = "/*\n * Make a surface from the properties a client gave to IOSurfaceCreate()."
    replace_once(surface, anchor, '#include "DodgeSurfaceLayout.inc"\n\n' + anchor)
    replace_once(
        surface, '\tbpr = dictNumber(props, "IOSurfaceBytesPerRow", 0);',
        """\tbpr = dictNumber(props, "IOSurfaceBytesPerRow", 0);
\tconst uint32_t requestedRow = bpr;
\tconst bool uiImage = dodge_ui_image(width, height, requestedRow);
\tif (uiImage) {
\t\tbpr = dodge_ui_pitch(bpr, height, format, bpe, ew, eh, offset, planeCount,
\t\t    dictNumber(props, "IOSurfaceSliceCount", 0), dictNumber(props, "IOSurfaceAllocSize", 0),
\t\t    parent == NULL && wrapped == NULL && planeInfo == NULL && !onePlane &&
\t\t    props->getObject("IOSurfaceAddress") == NULL);
\t}""",
    )
    replace_once(
        surface, '\talloc = dictNumber(props, "IOSurfaceAllocSize", 0);',
        """\talloc = dictNumber(props, "IOSurfaceAllocSize", 0);
\t/* Include the padding in the allocation, not just the returned description. */
\tif (uiImage && bpr != requestedRow && alloc < needed && needed <= MINISURF_MAX_ALLOC) {
\t\talloc = (uint32_t)needed;
\t}""",
    )
    # The pre-existing trace covers only the first 24 creations. The two
    # rejected R10 images had IDs 1183 and 1202. Log layout, never pixels.
    replace_once(
        surface, '\tIOLockUnlock(gSurfaceLock);\n\n\t*error = kIOReturnSuccess;\n\treturn s;',
        """\tIOLockUnlock(gSurfaceLock);
\tif (uiImage) {
\t\tstatic unsigned counts[2];
\t\tif (__atomic_fetch_add(&counts[bpr != requestedRow ? 1 : 0], 1u, __ATOMIC_RELAXED) < 8) {
\t\t\tchar creator[32] = "?";
\t\t\tproc_selfname(creator, sizeof(creator));
\t\t\tIOLog("dodge: UI surface %#x %s %ux%u fmt %#x row %u -> %u bytes %u planes %u parent %u client %u\\n",
\t\t\t    sid, creator, width, height, format, requestedRow, bpr, info->allocSize,
\t\t\t    planeCount, info->parentID, (unsigned)(wrapped != NULL));
\t\t}
\t}

\t*error = kIOReturnSuccess;
\treturn s;""",
    )


def patch_frame_source_protection(iokit: Path) -> None:
    """Opt-in source protection, independent of the panel's two destination slots."""
    surface = iokit / "MiniIOSurface.cpp"
    header = iokit / "MiniIOSurface.h"
    cpp = iokit / "MiniIOMobileFramebuffer.cpp"
    pacing = iokit / "MiniFramebufferPacing.inc"
    replace_once(
        header, "MiniIOSurface * MiniIOSurfaceCopy(uint32_t sid);",
        """MiniIOSurface * MiniIOSurfaceCopy(uint32_t sid);
MiniIOSurface * MiniIOSurfaceAcquireDisplay(uint32_t sid);
void            MiniIOSurfaceReleaseDisplay(MiniIOSurface * surface);""",
    )
    replace_once(
        surface, "\tstatic void deliverZeroUses(void);",
        "\tstatic void deliverZeroUses(void);\n\tfriend void MiniIOSurfaceReleaseDisplay(MiniIOSurface *);",
    )
    # Use the existing parent, opt-out and last-user notification rules.
    # A holder alone prevents deallocation, but not reuse by the producer.
    replace_once(
        surface, '#include "MiniIOSurfaceNotifier.inc"',
        """#include "MiniIOSurfaceNotifier.inc"

MiniIOSurface *
MiniIOSurfaceAcquireDisplay(uint32_t sid)
{
\tif (gSurfaceLock == NULL || sid == 0 || sid >= MINISURF_TABLE_SIZE) return NULL;
\tlockSurfaceRefs();
\tMiniIOSurface *s = gSurfaceTable[sid];
\tif (s != NULL) {
\t\tsurfaceHold(s);
\t\tchangeSurfaceUse(s, 0, 1);
\t}
\tIOLockUnlock(gSurfaceLock);
\treturn s;
}

void
MiniIOSurfaceReleaseDisplay(MiniIOSurface *s)
{
\tif (s == NULL) return;
\tlockSurfaceRefs();
\tchangeSurfaceUse(s, 0, -1);
\tIOSurfaceRootUserClient::deliverZeroUses();
\tsurfaceUnhold(s);
\tIOLockUnlock(gSurfaceLock);
}""",
    )
    replace_once(
        iokit / "MiniIOSurfaceNotifier.inc", "\t\ts->shared()->useCount = uses;",
        "\t\t__atomic_store_n(&s->shared()->useCount, uses, __ATOMIC_RELEASE);",
    )
    replace_once(
        cpp, 'static TUNABLE(uint32_t, gFilter, "fb_filter", 1);',
        """static TUNABLE(uint32_t, gFilter, "fb_filter", 1);
static TUNABLE(uint32_t, gDodgeProtectFrameSourceRequest, "dodge_surface_hold", 0);
static bool gDodgeProtectFrameSource;""",
    )
    replace_once(
        cpp, "\tfSwapLock = IOLockAlloc();",
        """\tfSwapLock = IOLockAlloc();
\t/* Only the normal copy path: deferred filtering may re-read a source later. */
\tgDodgeProtectFrameSource = gDodgeProtectFrameSourceRequest == 1 && gFlip == 2 && gFilter != 2 && platform_is_dodge();
\tif (gDodgeProtectFrameSource) IOLog("dodge: display source held through copy\\n");""",
    )
    replace_once(
        cpp, "\t\tfSwapSurfaces[slot][layer] = sid != 0 ? MiniIOSurfaceCopy(sid) : NULL;",
        """\t\tfSwapSurfaces[slot][layer] = sid == 0 ? NULL :
\t\t    (gDodgeProtectFrameSource ? MiniIOSurfaceAcquireDisplay(sid) : MiniIOSurfaceCopy(sid));""",
    )
    # With protected sources, release the layers outside both framebuffer
    # locks, then free exactly one queue slot on every exit. The native path
    # can do this as soon as its private copy has passed the stamp check.
    text = cpp.read_text(encoding="utf-8")
    before, body = text.split("\nIOMobileFramebuffer::show(", 1)
    if body.count("finishSwapLocked();") != 4:
        raise RuntimeError("Unexpected display completion paths")
    body = body.replace("finishSwapLocked();", "if (!gDodgeProtectFrameSource) finishSwapLocked();")
    cpp.write_text(before + "\nIOMobileFramebuffer::show(" + body, encoding="utf-8")
    replace_once(cpp, "\tvoid show(const uint8_t * swap, MiniIOSurface ** surfaces);",
                 """\tvoid show(const uint8_t * swap, MiniIOSurface ** surfaces, bool &released);
\tvoid releaseDodgeFrame(MiniIOSurface **surfaces);
\tvoid discardDodgeFrame(void);""")
    replace_once(cpp, "IOMobileFramebuffer::show(const uint8_t * swap, MiniIOSurface ** surfaces)",
                 "IOMobileFramebuffer::show(const uint8_t * swap, MiniIOSurface ** surfaces, bool &released)")
    replace_once(
        pacing, "\t\t\tshow(swap, surfaces);",
        """\t\t\tbool released = false;
\t\t\tshow(swap, surfaces, released);
\t\t\tif (gDodgeProtectFrameSource && !released) releaseDodgeFrame(surfaces);""",
    )
    # GPU waits drop gGPULock to let other submissions proceed. Retain the
    # actual fence waited for, not whatever is current after the wait.
    replace_once(
        header, "bool            MiniIOSurfaceDrawn(MiniIOSurface * surface, uint64_t milliseconds);",
        """bool            MiniIOSurfaceDrawn(MiniIOSurface * surface, uint64_t milliseconds);
struct DodgeFrameStamp {
\tuint32_t fence, seed;
};
bool            MiniIOSurfaceWaitForFrame(MiniIOSurface *, uint64_t, DodgeFrameStamp *);""",
    )
    replace_once(iokit / "AnnibaleGPUSubmit.inc", "\t\t\t\tb->surface->drawn = request->fence;",
                 "\t\t\t\t__atomic_store_n(&b->surface->drawn, request->fence, __ATOMIC_RELEASE);")
    replace_once(iokit / "MiniIOSurfaceUserClient.inc", "\t\t\tsh->seed++;",
                 "\t\t\t__atomic_fetch_add(&sh->seed, 1u, __ATOMIC_RELEASE);")
    replace_once(
        iokit / "AnnibaleGPU.cpp",
        """\tuint32_t fence = surface->drawn;
\tbool done = true;
\tbool syncCache = false;

\tif (gGPULock != NULL) {
\t\tIOLockLock(gGPULock);""",
        """\treturn MiniIOSurfaceWaitForFrame(surface, milliseconds, NULL);
}

bool
MiniIOSurfaceWaitForFrame(MiniIOSurface *surface, uint64_t milliseconds, DodgeFrameStamp *stamp)
{
\tbool done = true;
\tbool syncCache = false;

\tif (stamp != NULL && gGPULock == NULL) {
\t\tstamp->fence = 0;
\t\tstamp->seed = __atomic_load_n(&surface->shared()->seed, __ATOMIC_ACQUIRE);
\t}
\tif (gGPULock != NULL) {
\t\tIOLockLock(gGPULock);
\t\tuint32_t fence = surface->drawn;
\t\tif (stamp != NULL) stamp->fence = fence;""",
    )
    replace_once(
        iokit / "AnnibaleGPU.cpp", "\t\tif (done && fence != 0 && surface->cpuSyncedFence != fence) {",
        """\t\tif (done && stamp != NULL) stamp->seed = __atomic_load_n(&surface->shared()->seed, __ATOMIC_ACQUIRE);
\t\tif (done && fence != 0 && surface->cpuSyncedFence != fence) {""",
    )
    replace_once(
        cpp, "\tbool unfinished = false, gpu_up = true;",
        """\tbool unfinished = false, gpu_up = true;
\tconst bool protect = gDodgeProtectFrameSource && flip.ready && dodge_flip.intfs;
\tDodgeFrameStamp stamps[SWAP_LAYERS] = {};""",
    )
    replace_once(
        cpp, "!MiniIOSurfaceDrawn(surfaces[layer], SWAP_GPU_MS)",
        "!MiniIOSurfaceWaitForFrame(surfaces[layer], SWAP_GPU_MS, protect ? &stamps[layer] : NULL)",
    )
    # Only discard a private off-screen copy. The presenter still owns the
    # sources and finishes the queue slot exactly once after show() returns.
    replace_once(
        cpp, "\tflip_present(swap_id);",
        """\tif (protect) {
\t\tfor (unsigned layer = 0; layer < SWAP_LAYERS; layer++) {
\t\t\tMiniIOSurface *s = surfaces[layer];
\t\t\tif (s == NULL) continue;
\t\t\tuint32_t latest = __atomic_load_n(&s->drawn, __ATOMIC_ACQUIRE);
\t\t\tuint32_t seed = __atomic_load_n(&s->shared()->seed, __ATOMIC_ACQUIRE);
\t\t\tif (latest == stamps[layer].fence && seed == stamps[layer].seed) continue;
\t\t\tstatic unsigned dropped;
\t\t\tif (++dropped <= 4 || (dropped & (dropped - 1)) == 0) {
\t\t\t\tIOLog("dodge: frame source changed #%u swap %u sid %u fence %u/%u seed %u/%u\\n",
\t\t\t\t    dropped, swap_id, s->sid, stamps[layer].fence, latest, stamps[layer].seed, seed);
\t\t\t}
\t\t\tdiscardDodgeFrame();
\t\t\treturn;
\t\t}
\t}
\tflip_present(swap_id);""",
    )


def patch_adaptive_refresh(iokit: Path, repo_root: Path) -> None:
    """Use the verified AA569 timing, with a fixed 60 Hz fallback for other handoffs."""
    source = repo_root / "kernel/files/iokit/Kernel/DodgeAdaptiveRefresh.inc"
    shutil.copy2(source, iokit / source.name)
    # On PJZ110 launchd starts while GenericARMPE::start is still running.
    # R11 saw it 320 ms into two 200 ms samples, before the mode change.
    # Let the independent services start first. Keep the panel and backlight
    # together and finish qualification before any client sees display modes.
    replace_once(iokit / "MiniDrivers.h", "void MiniIOMobileFramebufferStart(IOService * provider);",
                 "bool DodgeAdaptiveRefreshRequested(void);\nvoid MiniIOMobileFramebufferStart(IOService * provider);")
    platform = iokit / "GenericARMPE.cpp"
    replace_once(platform, "\tMiniIOMobileFramebufferStart(this);\n\tMiniAppleARMBacklightStart(this);",
                 """\tconst bool panelLast = DodgeAdaptiveRefreshRequested();
\tconst auto startPanel = [this] {
\t\tMiniIOMobileFramebufferStart(this);
\t\tMiniAppleARMBacklightStart(this);
\t};
\tif (!panelLast) startPanel();""")
    replace_once(platform, "\tMiniIONetworkStackStart();\n\treturn true;",
                 """\tMiniIONetworkStackStart();
\tif (panelLast) {
\t\tIOLog("dodge: starting AA569 display after platform services\\n");
\t\tstartPanel();
\t}
\treturn true;""")
    dcs = iokit / "MiniFramebufferDCS.inc"
    flip = iokit / "MiniFramebufferFlip.inc"
    cpp = iokit / "MiniIOMobileFramebuffer.cpp"
    pacing = iokit / "MiniFramebufferPacing.inc"
    # The original brightness path uses HS transfers and can sleep. The
    # AA569 path also needs LP reads and a bounded, non-sleeping teardown.
    replace_once(dcs, "dcs_send(const uint32_t * words, unsigned n, uint32_t length)",
                 "dcs_send(const uint32_t * words, unsigned n, uint32_t length, bool lowPower = false, bool maySleep = true)")
    replace_once(dcs, "(dma & ~DSI_DMA_CLEAR) | DSI_DMA_EMBEDDED);",
                 "(dma & ~DSI_DMA_CLEAR) | DSI_DMA_EMBEDDED | (lowPower ? (1u << 26) : 0u));")
    replace_once(dcs, "if (polls < DCS_DONE_SPINS) {", "if (!maySleep || polls < DCS_DONE_SPINS) {")
    replace_once(flip, "/* Where the next frame is drawn:", '#include "DodgeAdaptiveRefresh.inc"\n\n/* Where the next frame is drawn:')
    replace_once(flip, "\tif (flip.pending && !flip_taken(40000, true)) {",
                 """\tif (flip.pending && !flip_taken(40000, true) &&
\t    (!dodge_resume_continuous() || !flip_taken(40000, true))) {""")
    # Both timeout paths run on the presenter with fLock held. If demand
    # mode was faster than automatic refresh, update the iOS timing too.
    replace_once(cpp, "\tfBase = target;",
                 """\tfBase = target;
\tif (dodge_refresh.republish) {
\t\tdodge_refresh.republish = false;
\t\tpublishModes();
\t}""")
    replace_once(cpp, "\tif (flip.watch_began == 0) {",
                 """\tif (dodge_refresh.triggered && dodge_resume_continuous()) {
\t\tdodge_refresh.republish = false;
\t\tpublishModes();
\t}
\tif (flip.watch_began == 0) {""")
    replace_once(flip, "MiniIOMobileFramebufferQuiesce(void)\n{",
                 "MiniIOMobileFramebufferQuiesce(void)\n{\n\tif (!dodge_restore_automatic()) return false;")
    replace_once(flip, "\tbool scaled = flip_dpu_scale_restore(false);",
                 """\tif (!dodge_restore_timing()) {
\t\tannibale_tl("dodge: display timing restore unconfirmed\\n");
\t\treturn false;
\t}
\tbool scaled = flip_dpu_scale_restore(false);""")
    replace_once(flip, "MiniIOMobileFramebufferPowerOff(void)\n{",
                 "MiniIOMobileFramebufferPowerOff(void)\n{\n\t(void)dodge_restore_timing();")
    # Measure before publishing the timing and before any CoreAnimation client opens.
    replace_once(cpp, "\tflip_start(vinfo.v_physaddr, fBase, fRowBytes * fPanelHeight, fPanelHeight);",
                 """\tflip_start(vinfo.v_physaddr, fBase, fRowBytes * fPanelHeight, fPanelHeight);
\tdodge_refresh_start();""")
    replace_once(cpp, "refreshHz(void)\n{", """refreshHz(void)
{
\tuint32_t measured = __atomic_load_n(&dodge_refresh.peak, __ATOMIC_ACQUIRE);
\tif (measured) return measured;""")
    replace_once(pacing, "uint32_t told = gCARefreshHz;",
                 "uint32_t told = dodge_refresh.peak ? dodge_refresh.peak : gCARefreshHz;")
    replace_once(pacing, '\tsetNumber(refresh, "displayMaxRefreshInterval", interval);',
                 """\t/* A proven high-rate transfer path can still fail the idle test. */
\tbool adaptive = dodge_refresh.triggered && dodge_refresh.floor_set;
\tsetNumber(refresh, "displayMaxRefreshInterval", adaptive ? (1ULL << 32) / 10 : interval);""")
    replace_once(cpp, "\t\treportFrameTimes();", "\t\treportFrameTimes();\n\t\tdodge_refresh_stats();")
    replace_once(cpp, '\tpublishModes();\n\tsetName("disp0");',
                 '\tdodge_refresh_stats();\n\tpublishModes();\n\tsetName("disp0");')


def patch_display_pipeline(iokit: Path, repo_root: Path) -> None:
    """Overlap native copies with AA569 transfers without queueing another iOS surface."""
    source = repo_root / "kernel/files/iokit/Kernel/DodgeDisplayPipeline.inc"
    shutil.copy2(source, iokit / source.name)
    cpp = iokit / "MiniIOMobileFramebuffer.cpp"
    rows = iokit / "MiniFramebufferRows.inc"
    replace_once(cpp, '#include "MiniFramebufferPacing.inc"',
                 '#include "DodgeDisplayPipeline.inc"\n#include "MiniFramebufferPacing.inc"')
    # Report the time actually spent waiting in SwapEnd. The existing
    # "swaps waited" statistic counts even a handoff that took a few us.
    replace_once(cpp, "\tuint64_t        fSwapTime;",
                 "\tuint64_t        fDodgeBlocked;\n\tuint64_t        fSwapTime;")
    replace_once(cpp, "\tfStatHeld += fSwapsWaiting >= swapQueue();",
                 """\tbool blocked = fSwapsWaiting >= swapQueue();
\tuint64_t blocked_at = blocked && gDodgeProtectFrameSource ? mach_absolute_time() : 0;""")
    replace_once(cpp, "\t\t\tfStatLost++;                    /* (the GPU has stopped answering:",
                 """\t\t\tfStatHeld++;
\t\t\tif (blocked_at) fDodgeBlocked += mach_absolute_time() - blocked_at;
\t\t\tfStatLost++;                    /* (the GPU has stopped answering:""")
    replace_once(cpp, "\tunsigned slot = (fSwapFirst + fSwapsWaiting) % SWAP_QUEUE;",
                 """\tfStatHeld += blocked;
\tif (blocked_at) fDodgeBlocked += mach_absolute_time() - blocked_at;
\tunsigned slot = (fSwapFirst + fSwapsWaiting) % SWAP_QUEUE;""")
    replace_once(cpp, "\t\tunsigned different;",
                 """\t\tunsigned different;
\t\tIOLockLock(fSwapLock);
\t\tuint32_t held = fStatHeld, lost = fStatLost, late = fStatSwapsLate;
\t\tuint64_t blocked = fDodgeBlocked;
\t\tfStatHeld = fStatLost = fStatSwapsLate = 0;
\t\tfDodgeBlocked = 0;
\t\tIOLockUnlock(fSwapLock);""")
    replace_once(cpp, "\t\t    fStatHeld, fStatLost, fStatSwapsLate);", "\t\t    held, lost, late);")
    replace_once(cpp, "\n\t\tfStatSwapsLate = 0;\n", "\n")
    replace_once(cpp, "\t\tfStatHeld = fStatLost = fStatOnBeat = 0;", "\t\tfStatOnBeat = 0;")
    replace_once(cpp, "\twhile ((target = flip_target(fBase)) == NULL) {",
                 """\tbool pipeline = protect && dodge_refresh.triggered && dodge_refresh.peak == 120 &&
\t    fGraphics && !fRecBase && !fDiff && !gTouchLat && fSwapsShown >= 8 &&
\t    surfaces[0] && !surfaces[1] && !surfaces[2] && !surfaces[3] &&
\t    surfaces[0]->info.pixelFormat == FOURCC('B', 'G', 'R', 'A') &&
\t    surfaces[0]->info.width == 1440 && surfaces[0]->info.height == 3168 &&
\t    surfaces[0]->info.bytesPerElement == 4 && !surfaces[0]->info.planeCount;
\tbool overlap = pipeline && dodge_spare_ready();
\twhile ((target = overlap ? flip.va[flip.shown ^ 1] : flip_target(fBase)) == NULL) {""")
    replace_once(cpp, "\tnoteLatch(copy_began);\n\tRowTiming row_timing = {};",
                 """\tif (!overlap) noteLatch(copy_began);
\tuint64_t rows_at = pipeline ? mach_absolute_time() : 0;
\tRowTiming row_timing = {};""")
    replace_once(cpp, "\tflip_present(swap_id);",
                 """\tif (pipeline) {
\t\tuint64_t cost = mach_absolute_time() - rows_at;
\t\tdodge_pipeline.frames++;
\t\tdodge_pipeline.acquire += rows_at - copy_began;
\t\tdodge_pipeline.rows += cost;
\t\tif (cost > dodge_pipeline.longest_rows) dodge_pipeline.longest_rows = cost;
\t}
\tif (overlap) {
\t\t/* Only the private slot is needed from here. The previous display
\t\t * transfer can drain in parallel with the next iOS submission. */
\t\trecorded = NULL;
\t\tuint64_t release_at = mach_absolute_time();
\t\tIOLockUnlock(fLock);
\t\treleaseDodgeFrame(surfaces);
\t\treleased = true;
\t\tIOLockLock(fLock);
\t\tuint64_t tail = mach_absolute_time();
\t\tdodge_pipeline.release += tail - release_at;
\t\tdodge_pipeline.overlapped++;
\t\tbool finished = dodge_finish_transfer(target);
\t\tdodge_pipeline.tail += mach_absolute_time() - tail;
\t\tif (!finished) {
\t\t\tdodge_pipeline.missed++;
\t\t\tdodge_refresh.overlap = false;
\t\t\tIOLog("dodge: native overlap stopped, previous transfer unconfirmed\\n");
\t\t\tdiscardDodgeFrame();
\t\t\treturn;
\t\t}
\t\tnoteLatch(tail);
\t}
\tif (flip.drew && dodge_refresh.overlap) {
\t\tdodge_refresh.launched_idle = pipeline && !flip.pending && !dodge_flip.pending && dodge_tx_idle();
\t}
\tflip_present(swap_id);""")
    replace_once(cpp, "\tif (fGraphics) {\n\t\trecordFrame(swap, recorded,",
                 "\tif (fGraphics && !released) {\n\t\trecordFrame(swap, recorded,")
    replace_once(cpp, "\t\tdodge_refresh_stats();",
                 "\t\tdodge_refresh_stats();\n\t\tdodge_report_pipeline(blocked, held);")

    # One partition per helper, one rendezvous. Copy a changed row while
    # it is hot, including rows changed since this particular slot's last
    # use. Compare all rows so an identical swap never inflates the FPS.
    replace_once(rows, "\tbool            filter, unscaled, allDirty, hashPhase, hashKnown, dpuScaleCopy, dpuScaleWhole;",
                 """\tbool            filter, unscaled, allDirty, hashPhase, hashKnown, dpuScaleCopy, dpuScaleWhole;
\tbool            nativeCopy;""")
    replace_once(rows, "\t\tfRowHash[r] = h0;",
                 """\t\tfRowHash[r] = h0;
\t\tif (job->nativeCopy && (job->allDirty || fRowChanged[r] > job->bufferSeq)) {
\t\t\tmemcpy(job->dstBase + (size_t)r * 5760, w, 5760);
\t\t}""")
    replace_once(rows, "\tif (fWholeFrames >= 2 && fUnhashed < ROWS_UNHASHED) {",
                 """\tbool native = gDodgeProtectFrameSource && dodge_refresh.triggered && dodge_refresh.peak == 120 &&
\t    flip.ready && fSwapsShown >= 8 && !job->dpuScaleCopy && !fIsland.h && !fRecBase && !gTouchLat &&
\t    fPanelWidth == 1440 && fPanelHeight == 3168 && fRowBytes == 5760 &&
\t    job->unscaled && !job->sx && !job->sy && !job->px0 && !job->py0 &&
\t    job->sw == 1440 && job->sh == 3168 && job->stride >= 5760 &&
\t    job->pixelFormat == FOURCC('B', 'G', 'R', 'A') && fBase == flip.va[flip.shown ^ 1];
\tif (!native && fWholeFrames >= 2 && fUnhashed < ROWS_UNHASHED) {""")
    replace_once(rows, "\tjob->hashKnown = known;",
                 """\tjob->hashKnown = known;
\tif (native) {
\t\tjob->nativeCopy = true;
\t\tjob->dstBase = fBase;
\t\tjob->allDirty = !known || fAllChangedSeq > job->bufferSeq;
\t\tdodge_pipeline.fused++;
\t}""")
    replace_once(rows, "\tif (!has_dirty_band) {\n\t\tfStatUnchanged++;",
                 """\tif (!has_dirty_band) {
\t\t/* Fusing may already have repaired rows left stale in the spare
\t\t * by an earlier flip. Do not repair them again on every idle swap. */
\t\tif (job.nativeCopy) {
\t\t\tfBufferSeq[targetBuf] = fRowSeq;
\t\t\tfLastBufSeqAfter = fRowSeq;
\t\t}
\t\tfStatUnchanged++;""")
    replace_once(rows, "\tbool inline_draw = fThreads <= 1 || fDiff ||",
                 """\tif (job.nativeCopy) {
\t\tfBufferSeq[targetBuf] = fRowSeq;
\t\tfLastBufSeqAfter = fRowSeq;
\t\treturn;
\t}
\tbool inline_draw = fThreads <= 1 || fDiff ||""")


def patch_interactive_clocks(bsd: Path) -> None:
    """Use the existing governor wake, never change clocks from an input handler."""
    hfi = bsd / "dev/adreno8/adreno8_hfi.c"
    replace_once(hfi, "uint32_t adreno8_speed_floor = 1, adreno8_touch_ms = 300;",
                 """extern bool platform_is_dodge(void);
uint32_t adreno8_speed_floor = 1, adreno8_touch_ms = 300;
static bool dodge_preparing_gx;""")
    replace_once(hfi.with_name("adreno8.c"),
                 '\tPE_parse_boot_argn("adreno8_touch_ms", &adreno8_touch_ms, sizeof(adreno8_touch_ms));',
                 '''\textern bool platform_is_dodge(void);
\tif (!PE_parse_boot_argn("adreno8_touch_ms", &adreno8_touch_ms, sizeof(adreno8_touch_ms)) &&
\t    platform_is_dodge()) adreno8_touch_ms = 800;''')
    replace_once(hfi, "\t\tif (!interactive_boost || adreno8_speed_now > 1 || adreno8_speed_limit == 1) {",
                 """\t\t/* A touch can also arrive between 100 ms samples while GX
\t\t * sits at an intermediate gear. Do not accelerate thermal recovery. */
\t\tbool early = platform_is_dodge() && touch_boost && adreno8_speed_limit == adreno8_speed_asked &&
\t\t    adreno8_speed_now < adreno8_speed_limit;
\t\tif (!interactive_boost || (adreno8_speed_now > 1 && !early) || adreno8_speed_limit == 1) {""")
    replace_once(hfi, '\tif (!adreno8_context_drained("GPU speed", SPEED_DRAIN_US)) {',
                 '''\t/* Yield a speculative raise or a nonthermal downshift to
\t * outstanding work instead of draining the ring under gGPULock. */
\tbool optional = platform_is_dodge() && adreno8_speed_limit >= adreno8_speed_now &&
\t    (dodge_preparing_gx || want < adreno8_speed_now);
\tif (!adreno8_context_drained("GPU speed", optional ? 0 : SPEED_DRAIN_US)) {''')
    replace_once(hfi, "\tif (adreno8_speed_now <= 1 || adreno8_speed_ticked == 0 || adreno8_speed_ticked > now) {",
                 """\t/* The touch interrupt already woke the CPU governor. It calls
\t * here only after a successful try-lock on a live GPU. Use that
\t * opportunity before the first compositing command arrives. */
\tif (platform_is_dodge() && touched && touched <= now && adreno8_speed_ticked &&
\t    adreno8_speed_ticked <= now && adreno8_speed_now < adreno8_speed_limit &&
\t    adreno8_speed_limit == adreno8_speed_asked && adreno8_speed_asked > 1) {
\t\tuint64_t age;
\t\tabsolutetime_to_nanoseconds(now - touched, &age);
\t\tif (age < 50000000ull) {
\t\t\tuint32_t before = adreno8_speed_now;
\t\t\tdodge_preparing_gx = true;
\t\t\tadreno8_speed_tick();
\t\t\tdodge_preparing_gx = false;
\t\t\tif (adreno8_speed_now > before) {
\t\t\t\tstatic unsigned raised;
\t\t\t\tif (raised++ < 12) printf("dodge: touch GX %u -> %u MHz at %llu us\\n",
\t\t\t\t    adreno8_gx_hz[before] / 1000000, adreno8_gx_hz[adreno8_speed_now] / 1000000,
\t\t\t\t    (unsigned long long)(age / 1000));
\t\t\t}
\t\t\treturn;
\t\t}
\t}
\tif (adreno8_speed_now <= 1 || adreno8_speed_ticked == 0 || adreno8_speed_ticked > now) {""")
    # Keep the touch floor through the spring animation. perf_want still
    # clamps every tick to the sensor-based cap and the configured ceiling.
    cpu = bsd / "dev/annibale/annibale_cpufreq.c"
    replace_once(cpu, "#define BOOST_MS                300",
                 "#define BOOST_MS                (platform_is_dodge() ? 550 : 300)")


def patch_direct_display(iokit: Path, repo_root: Path) -> None:
    for name in ("DodgeScanout.inc", "DodgeRetirement.inc"):
        shutil.copy2(repo_root / "kernel/files/iokit/Kernel" / name, iokit / name)
    cpp = iokit / "MiniIOMobileFramebuffer.cpp"
    flip = iokit / "MiniFramebufferFlip.inc"
    gpu = iokit / "AnnibaleGPU.cpp"
    submit = iokit / "AnnibaleGPUSubmit.inc"
    replace_once(flip, '#include "DodgeAdaptiveRefresh.inc"',
                 '#include "DodgeAdaptiveRefresh.inc"\n#include "DodgeScanout.inc"')
    replace_once(flip, "MiniIOMobileFramebufferQuiesce(void)\n{",
                 "MiniIOMobileFramebufferQuiesce(void)\n{\n\tif (!dd_restore()) return false;")
    replace_once(flip, "MiniIOMobileFramebufferPowerOff(void)\n{",
                 "MiniIOMobileFramebufferPowerOff(void)\n{\n\tif (!dd_restore()) return;")
    replace_once(cpp, "\tvoid discardDodgeFrame(void);", """\tvoid discardDodgeFrame(void);
\tstatic void dodgeReaper(void *, wait_result_t);
\tbool dodgePresent(const uint8_t *, MiniIOSurface **, const DodgeFrameStamp &);""")
    replace_once(cpp, '#include "MiniFramebufferPacing.inc"',
                 '#include "MiniFramebufferPacing.inc"\n#include "DodgeRetirement.inc"')
    # The presenter owns the head slot through show(). Keep the timestamp
    # from SwapEnd (before waiting for a credit) with that particular slot.
    replace_once(cpp, "\tuint64_t        fDodgeBlocked;",
                 "\tuint64_t        fDodgeBlocked, fDodgeSubmitted[SWAP_QUEUE];")
    replace_once(cpp, "\tmemcpy(fSwap[slot], swap, SWAP_SIZE);",
                 "\tfDodgeSubmitted[slot] = now;\n\tmemcpy(fSwap[slot], swap, SWAP_SIZE);")
    replace_once(cpp, "\tDodgeFrameStamp stamps[SWAP_LAYERS] = {};",
                 "\tDodgeFrameStamp stamps[SWAP_LAYERS] = {};\n\tuint64_t entered = began;")
    # Keep CoreAnimation notifications phase-locked across a late callback.
    # The panel still has to confirm each individual scan independently.
    client = iokit / "MiniFramebufferUserClient.inc"
    replace_once(client, """\tfVSyncTime += period;
\tif (fVSyncTime <= now || fVSyncTime > now + 2 * period) {""",
                 """\tif (gDodgeProtectFrameSource && refreshHz() == 120 && period) {
\t\t/* Round the 24 MHz counter to the nearest tick. */
\t\tnanoseconds_to_absolutetime((NSEC_PER_SEC + 119) / 120, &period);
\t\tif (!fVSyncTime || fVSyncTime > now + period) fVSyncTime = now;
\t\tfVSyncTime += period;
\t\tif (fVSyncTime <= now)
\t\t\tfVSyncTime += ((now - fVSyncTime) / period + 1) * period;
\t\tthread_call_enter_delayed_with_leeway(fVSyncCall, NULL, fVSyncTime, 0, THREAD_CALL_DELAY_SYS_CRITICAL);
\t\treturn;
\t}
\tfVSyncTime += period;
\tif (fVSyncTime <= now || fVSyncTime > now + 2 * period) {""")
    replace_once(iokit / "MiniFramebufferPacing.inc",
                 "nanoseconds_to_absolutetime(NSEC_PER_SEC / told, &ticks);",
                 """nanoseconds_to_absolutetime(told == 120 && platform_is_dodge() ?
\t    (NSEC_PER_SEC + 119) / 120 : NSEC_PER_SEC / told, &ticks);""")
    replace_once(cpp, "\tdodge_refresh_start();", """\tdodge_refresh_start();
\tif (gDodgeProtectFrameSource && gDodgeDirect == 1 && !gDiff && !gTouchLat && !gRecSeconds) {
\t\tdodge_scan_start();
\t\tif (dodge_scan.armed) {
\t\t\tif (panel_thread_start(&IOMobileFramebuffer::dodgeReaper, this, &thread) == KERN_SUCCESS) {
\t\t\t\tthread_set_thread_name(thread, "AA569 frame retirement");
\t\t\t\tthread_deallocate(thread);
\t\t\t} else dodge_scan.armed = false;
\t\t}
\t}""")
    replace_once(cpp, "\tbool overlap = pipeline && dodge_spare_ready();", """\tRowTiming row_timing = {};
\tif (dodge_scan.pending) {
\t\tAbsoluteTime deadline;
\t\tclock_interval_to_deadline(50, kMillisecondScale, &deadline);
\t\twhile (dodge_scan.pending) {
\t\t\tif (IOLockSleepDeadline(fLock, &dodge_scan.pending, deadline, THREAD_UNINT) == THREAD_TIMED_OUT &&
\t\t\t    dodge_scan.pending) {
\t\t\t\tdiscardDodgeFrame();
\t\t\t\treturn;
\t\t\t}
\t\t}
\t}
\tif (pipeline && dodgePresent(swap, surfaces, stamps[0])) {
\t\tif (gDodgeTimeline == 1 && dodge_scan.pending) {
\t\t\tdodge_scan.submitted = fDodgeSubmitted[fSwapFirst];
\t\t\tdodge_scan.entered = entered;
\t\t\tdodge_scan.ready = ready;
\t\t}
\t\tlayers = 1;
\t\tfSingleLayer = true;
\t\tfIslandFresh = false;
\t\tfRowHashRows = fWholeFrames = fUnhashed = 0;
\t\tfAllChangedSeq = ++fRowSeq;
\t\tflip.stale0 = 0;
\t\tflip.stale1 = (int32_t)flip.rows;
\t\tsource_begin = source_end = 0;
\t\tdrew_panel = dodge_scan.pending;
\t} else {
\tif (dodge_scan.armed) dodge_scan.misses++;
\tif ((dodge_scan.switched || dodge_scan.stalled) && !dd_restore()) {
\t\tdiscardDodgeFrame();
\t\treturn;
\t}
\tbool overlap = pipeline && dodge_spare_ready();""")
    replace_once(cpp, "\tRowTiming row_timing = {};\n\tsource_begin =", "\tsource_begin =")
    replace_once(cpp, "\tflip_present(swap_id);\n\tdrawn =", "\tflip_present(swap_id);\n\t}\n\tdrawn =")
    replace_once(cpp, "\t\tdodge_report_pipeline(blocked, held);",
                 "\t\tdodge_report_pipeline(blocked, held);\n\t\tdd_report();")
    # Lock order: presenter -> GPU. The submission path never enters the
    # presenter. Check again after gpuWait (it can drop gGPULock).
    replace_once(iokit / "MiniIOSurface.h", "struct DodgeFrameStamp {\n\tuint32_t fence, seed;\n};",
                 """struct DodgeFrameStamp {
\tuint32_t fence, seed;
};
bool MiniIOSurfaceBeginScan(MiniIOSurface *, const DodgeFrameStamp &);
void MiniIOSurfaceEndScan(MiniIOSurface *);""")
    replace_once(gpu, '#include "AnnibaleGPUWait.inc"', """#include "AnnibaleGPUWait.inc"

static MiniIOSurface *dodgeReading;

bool
MiniIOSurfaceBeginScan(MiniIOSurface *s, const DodgeFrameStamp &stamp)
{
\tif (!gGPULock || !gGPUCoherent || !stamp.fence) return false;
\tIOLockLock(gGPULock);
\tbool valid = !dodgeReading && !gGPUReported && s->drawn == stamp.fence &&
\t    __atomic_load_n(&s->shared()->seed, __ATOMIC_ACQUIRE) == stamp.seed &&
\t    annibale_gpu_ready() && annibale_gpu_done(stamp.fence);
\tif (valid) dodgeReading = s;
\tIOLockUnlock(gGPULock);
\treturn valid;
}

void
MiniIOSurfaceEndScan(MiniIOSurface *s)
{
\tIOLockLock(gGPULock);
\tif (s == dodgeReading) {
\t\tdodgeReading = NULL;
\t\tIOLockWakeup(gGPULock, &dodgeReading, false);
\t}
\tIOLockUnlock(gGPULock);
}""")
    replace_once(submit, "\tseg_room = mach_absolute_time();", """\tif (dodgeReading) {
\t\tAbsoluteTime deadline;
\t\tclock_interval_to_deadline(65, kMillisecondScale, &deadline);
\t\twhile (dodgeReading) {
\t\t\tbool conflict = false;
\t\t\tfor (uint32_t i = 0; i < request->nr_bos; i++) {
\t\t\t\tstruct gpu_buffer *b = buffer(bos[i].handle);
\t\t\t\tif (b && b->surface && (b->surface == dodgeReading ||
\t\t\t\t    b->surface->backing == dodgeReading->memory)) {
\t\t\t\t\tconflict = true;
\t\t\t\t\tbreak;
\t\t\t\t}
\t\t\t}
\t\t\tif (!conflict) break;
\t\t\tif (IOLockSleepDeadline(gGPULock, &dodgeReading, deadline, THREAD_UNINT) == THREAD_TIMED_OUT) {
\t\t\t\tioUnlock(io, acq);
\t\t\t\tret = kIOReturnTimeout;
\t\t\t\tgoto out;
\t\t\t}
\t\t}
\t}
\tseg_room = mach_absolute_time();""")
    # Avoid building a subdescriptor for metadata probes. A real import
    # still validates the range and retains the exact descriptor as before.
    memory = iokit / "AnnibaleGPUMemory.inc"
    replace_once(memory, """\tmemory = IOSubMemoryDescriptor::withSubRange(pixelsMemory, pixelsOffset, size, kIODirectionInOut);
\tif (memory == NULL || size == 0 || size > GPU_BUFFER_MAX) {
\t\tOSSafeReleaseNULL(memory);""", """\tif (!pixelsMemory || !size || size > GPU_BUFFER_MAX || pixelsOffset > pixelsMemory->getLength() ||
\t    size > pixelsMemory->getLength() - pixelsOffset) {""")
    replace_once(memory, """\t\trequest->handle = 0;
\t\tmemory->release();
\t\tMiniIOSurfaceDrop(s);
\t\treturn kIOReturnSuccess;
\t}
\tMiniIOSurfaceProbe""", """\t\trequest->handle = 0;
\t\tMiniIOSurfaceDrop(s);
\t\treturn kIOReturnSuccess;
\t}
\tmemory = IOSubMemoryDescriptor::withSubRange(pixelsMemory, pixelsOffset, size, kIODirectionInOut);
\tif (!memory) {
\t\tMiniIOSurfaceDrop(s);
\t\treturn kIOReturnNoMemory;
\t}
\tMiniIOSurfaceProbe""")


def patch_native_display(iokit: Path, repo_root: Path) -> None:
    cpp = iokit / "MiniIOMobileFramebuffer.cpp"
    flip = iokit / "MiniFramebufferFlip.inc"
    source = repo_root / "kernel/files/iokit/Kernel/DodgeDisplayBuffering.inc"
    shutil.copy2(source, iokit / source.name)
    replace_once(flip, "static void\nflip_note_taken(void)",
                 '#include "DodgeDisplayBuffering.inc"\n\nstatic void\nflip_note_taken(void)')
    # Both the polling loop and the final read after a timeout must confirm
    # the address change and the panel counter before a new submission.
    for indent in ("\t\t", "\t"):
        prefix = "\n" + indent + "if ((flip_rd(FLIP_CTL(flip.ctl) + FLIP_CTL_FLUSH) & flip.flush) == 0"
        replace_once(flip, prefix + ") {", prefix + " && dodge_flip_latched()) {")
    replace_once(flip, "\t\tflip_wr(FLIP_CTL(flip.ctl) + FLIP_CTL_START, 1);\n\t}",
                 """\t\tdodge_begin_flip(which);
\t\tflip_wr(FLIP_CTL(flip.ctl) + FLIP_CTL_START, 1);
\t} else {
\t\tdodge_begin_flip(which);
\t}""")
    replace_once(flip, "\tdpu_scale_report_scanout(flip.pa[which]);",
                 "\tif (!dodge_flip.intfs) dpu_scale_report_scanout(flip.pa[which]);")
    replace_once(
        flip,
        "static void\nflip_start(uint64_t fb, uint8_t * fbBase, uint32_t bytes, uint32_t rows)\n{\n\tuint64_t b;",
        """extern "C" bool platform_is_dodge(void);

static void
flip_start(uint64_t fb, uint8_t * fbBase, uint32_t bytes, uint32_t rows)
{
\tuint64_t b;

\tif (platform_is_dodge()) {
\t\t/* The loader's framebuffer stays, but the panel's brightness is still ours:
\t\t * bring MDSS up, map it (dcs_frames reads INTF1) and start the DCS engine, so
\t\t * a backlight request reaches the panel as DCS 0x51. Without this the whole
\t\t * dodge path skipped dcs_start() and every brightness request landed nowhere. */
\t\tif (gDcs != 0) {
\t\t\tif (!flip_clocks() || (flip.mdss = ml_io_map(FLIP_MDSS_PHYS, FLIP_MDSS_SIZE)) == 0) {
\t\t\t\tIOLog("MiniIOMobileFramebuffer: dodge: MDSS clocks or mapping missing, DCS stays off\\n");
\t\t\t} else {
\t\t\t\tdcs_start();
\t\t\t}
\t\t}
\t\tif (gDcs || gDim || gDpuScale || gFBIdleProbe || vinfo.v_width != 1440 ||
\t\t    vinfo.v_rowbytes != 5760 || !dodge_configure_display_buffers(fb, fbBase, bytes, rows)) {
\t\t\tIOLog("MiniIOMobileFramebuffer: dodge Phase 1: keeping GOP framebuffer (flip/dim/dcs off)\\n");
\t\t}
\t\treturn;
\t}""",
    )
    # Hardware pacing replaces the independent software delay only once the
    # guarded flip is live. A timed-out latch must not spin the presenter
    # forever (with a one-entry queue, fSwapsWaiting cannot exceed one).
    replace_once(cpp, "\tif (gOnTheBeat) {", "\tif (gOnTheBeat && !dodge_flip.intfs) {")
    replace_once(cpp, "\t\tif (refresh_failed || fSwapsWaiting > 1) {",
                 "\t\tif (dodge_flip.intfs || refresh_failed || fSwapsWaiting > 1) {")
    replace_once(cpp, "\tif (unfinished && !gpu_up) {",
                 """\tif (unfinished && dodge_flip.intfs && gpu_up) {
\t\t/* A partially rendered surface must never reach a scanout slot. */
\t\tIOLockLock(fSwapLock);
\t\tfStatLost++;
\t\tfinishSwapLocked();
\t\tIOLockUnlock(fSwapLock);
\t\treturn;
\t}
\tif (unfinished && !gpu_up) {""")
    replace_once(cpp, "after %u ms; shown as it is", "after %u ms")
    patch_ui_surface_layout(iokit, repo_root)
    patch_frame_source_protection(iokit)
    patch_adaptive_refresh(iokit, repo_root)
    patch_display_pipeline(iokit, repo_root)
    patch_direct_display(iokit, repo_root)
    # With no boot-time recording, the runtime arm path allocates on demand.
    replace_once(cpp, "\t} else if (ensureRecBuffer(96)) {",
                 "\t} else if (!platform_is_dodge() && ensureRecBuffer(96)) {")
    # The existing interval histogram excludes every gap >= 90 ms. Keep
    # those wall-clock gaps visible even for a completely stalled window.
    replace_once(cpp, "\tuint64_t        fLastFrame;",
                 "\tuint64_t        fDodgeMaxGap, fDodgeGapTime;\n\tuint64_t        fLastFrame;")
    replace_once(cpp, "\t\t\tbool counted = fLastFrameRefresh != 0 && refreshes > 0 && refreshes <= 240;",
                 "\t\t\tbool counted = !dodge_flip.intfs && fLastFrameRefresh != 0 && refreshes > 0 && refreshes <= 240;")
    replace_once(cpp, "\t\t\t\tfFramePauses++;",
                 """\t\t\t\tfFramePauses++;
\t\t\t\tfDodgeGapTime += nanos;
\t\t\t\tif (nanos > fDodgeMaxGap) fDodgeMaxGap = nanos;""")
    replace_once(cpp, "\tfFramePauses = fFrameLongest = 0;",
                 """\tif (fFramePauses && platform_is_dodge()) {
\t\tIOLog("dodge: presentation gaps >=90ms (includes idle): %u, total %llu ms, longest %llu ms\\n",
\t\t    fFramePauses, fDodgeGapTime, fDodgeMaxGap);
\t}
\tfDodgeGapTime = fDodgeMaxGap = 0;
\tfFramePauses = fFrameLongest = 0;""")


def patch_mic_gate(upstream_drivers: Path) -> None:
    """Let the capture graphs prepare as soon as the ADSP is up.

    annibale_mic.c waits for both the ADSP and a *playing* AudioReach stream before it
    votes the LPASS clocks. On the phone nothing plays at boot, so every attempt returned
    early and the binding sweep burned through all 34 DMIC combos inside two seconds
    ("combo N refused to start"), leaving nothing to try once AudioReach came up.
    """
    mic_c = upstream_drivers / "annibale_mic.c"
    replace_once(
        mic_c,
        "\tif (!annibale_adsp_is_hw_up() || !annibale_audio_reach_is_active()) {\n\t\treturn false;\n\t}",
        "\t/* dodge: the capture graphs need the DSP, not a playback stream. */\n"
        "\tif (!annibale_adsp_is_hw_up()) {\n"
        "\t\tstatic bool adsp_wait_logged;\n\n"
        "\t\tif (!adsp_wait_logged) {\n"
        "\t\t\tadsp_wait_logged = true;\n"
        "\t\t\tsay(\"mic: the ADSP is not up yet, the capture waits for it\\n\");\n"
        "\t\t}\n"
        "\t\treturn false;\n"
        "\t}\n"
        "\tif (!annibale_audio_reach_is_active()) {\n"
        "\t\tstatic bool idle_logged;\n\n"
        "\t\tif (!idle_logged) {\n"
        "\t\t\tidle_logged = true;\n"
        "\t\t\tsay(\"mic: AudioReach is idle, the capture starts anyway (dodge)\\n\");\n"
        "\t\t}\n"
        "\t}",
    )
    replace_once(
        mic_c,
        "\t\t\t\tif (mic_sweep && mic_combo_idx + 1 < (uint32_t)(sizeof(mic_combos) / sizeof(mic_combos[0]))\n",
        "\t\t\t\tif (mic_sweep && mic_hw_prepared && mic_combo_idx + 1 <"
        " (uint32_t)(sizeof(mic_combos) / sizeof(mic_combos[0]))\n",
    )
    replace_once(
        mic_c,
        "\t\tbool active = mic_capture_active();\n",
        "\t\t/* dodge: with the sweep on, the capture runs even before a client opens\n"
        "\t\t * the node, so the DMIC binding can be found without user space. */\n"
        "\t\tbool active = mic_capture_active() || mic_sweep != 0;\n",
    )


def patch_audio_trace(upstream_drivers: Path) -> None:
    """Whoever talks to /dev/annibale-audio, and how far it gets.

    iOS is silent in every app, yet the driver has been opened and its volume set to full: the
    question is whether anyone ever writes PCM. Log the first opens, ioctls and writes so that
    one boot answers it instead of a guess.
    """
    audio = upstream_drivers / "annibale_audio.c"
    replace_once(
        audio,
        "static int\naudio_open(__unused dev_t dev, __unused int flags, __unused int devtype, __unused struct proc *p)\n{\n\treturn 0;\n}\n",
        "static int\naudio_open(__unused dev_t dev, __unused int flags, __unused int devtype, __unused struct proc *p)\n{\n"
        "\tstatic uint32_t opens;\n\n"
        "\tprintf(\"annibale-audio: open #%u by %s[%d]\\n\", ++opens, p != NULL ? p->p_comm : \"?\",\n"
        "\t    p != NULL ? p->p_pid : 0);\n"
        "\treturn 0;\n}\n",
    )
    replace_once(
        audio,
        "static int\naudio_close(__unused dev_t dev, __unused int flags, __unused int devtype, __unused struct proc *p)\n{\n\treturn 0;\n}\n",
        "static int\naudio_close(__unused dev_t dev, __unused int flags, __unused int devtype, __unused struct proc *p)\n{\n"
        "\tstatic uint32_t closes;\n\n"
        "\tprintf(\"annibale-audio: close #%u by %s[%d]\\n\", ++closes, p != NULL ? p->p_comm : \"?\",\n"
        "\t    p != NULL ? p->p_pid : 0);\n"
        "\treturn 0;\n}\n",
    )
    replace_once(
        audio,
        "\tint16_t frames[CHUNK_FRAMES * ANNIBALE_AUDIO_CHANNELS];\n\tint error = 0;\n\n\twhile (uio_resid(uio) >= ANNIBALE_AUDIO_FRAME) {",
        "\tint16_t frames[CHUNK_FRAMES * ANNIBALE_AUDIO_CHANNELS];\n\tint error = 0;\n"
        "\tstatic uint32_t writes;\n\n"
        "\tif (++writes <= 3 || (writes % 2000u) == 0) {\n"
        "\t\tprintf(\"annibale-audio: write %lld bytes, %u writes so far\\n\",\n"
        "\t\t    (long long)uio_resid(uio), writes);\n"
        "\t}\n\n"
        "\twhile (uio_resid(uio) >= ANNIBALE_AUDIO_FRAME) {",
    )
    replace_once(
        audio,
        "\tconst struct annibale_audio_volume *volume = (const struct annibale_audio_volume *)(const void *)data;\n\n\tif (command != ANNIBALE_AUDIO_SET_VOLUME) {",
        "\tconst struct annibale_audio_volume *volume = (const struct annibale_audio_volume *)(const void *)data;\n"
        "\tstatic uint32_t ioctls;\n\n"
        "\tif (++ioctls <= 4 || (ioctls % 50u) == 0) {\n"
        "\t\tprintf(\"annibale-audio: ioctl %#lx from %s[%d] (%u so far)\\n\", (unsigned long)command,\n"
        "\t\t    p != NULL ? p->p_comm : \"?\", p != NULL ? p->p_pid : 0, ioctls);\n"
        "\t}\n\n"
        "\tif (command != ANNIBALE_AUDIO_SET_VOLUME) {",
    )


def patch_reach_trace(upstream_drivers: Path) -> None:
    """The sound that reaches the driver, then the sink, then nowhere.

    An earlier boot wrote 11.43 s of PCM with nothing lost by the sink, and nothing was heard.
    reach_audio_sink() can report a frame taken when it only copied it into a ring that was
    never allocated, and the feeder can stop for reasons only its own lines show. Log what the
    sink really took and what the feeder really fed, so one playback separates "no PCM at all"
    from "PCM fed to the DSP and lost past it".
    """
    reach = upstream_drivers / "annibale_audio_reach.c"
    replace_once(
        reach,
        "reach_audio_sink(const int16_t *frames, uint32_t count)\n{\n\tuint32_t taken = 0;\n",
        "reach_audio_sink(const int16_t *frames, uint32_t count)\n{\n\tuint32_t taken = 0;\n"
        "\tstatic uint32_t calls;\n\tuint32_t this_call = ++calls;\n\n",
    )
    replace_once(
        reach,
        "\tif (ring_storage == NULL) {\n\t\treturn count;\n\t}\n",
        "\tif (ring_storage == NULL) {\n"
        "\t\tif (this_call <= 4) {\n"
        "\t\t\tsay(\"sink #%u: %u frames taken nowhere, the ring was never allocated\\n\", this_call, count);\n"
        "\t\t}\n"
        "\t\treturn count;\n\t}\n",
    )
    replace_once(
        reach,
        "\tif (taken > 0) {\n\t\tthread_wakeup((event_t)__DEVOLATILE(void *, &in_flight_mask));\n\t}\n\treturn taken;\n}\n",
        "\tif (taken > 0) {\n\t\tthread_wakeup((event_t)__DEVOLATILE(void *, &in_flight_mask));\n\t}\n"
        "\tif (this_call <= 8 || (this_call % 469u) == 0) {\n"
        "\t\tsay(\"sink #%u: %u in, %u taken, %u frames waiting\\n\", this_call, count, taken,\n"
        "\t\t    ring_head - ring_tail);\n"
        "\t}\n"
        "\treturn taken;\n}\n",
    )
    audio = upstream_drivers / "annibale_audio.c"
    replace_once(
        audio,
        "\tlck_mtx_lock(&audio_lock);\n\tif (!rec_fed && !rec_mic) {\n\t\taudio_record(frames, count);\n\t}\n",
        "\tstatic uint32_t play_frames, play_said;\n\n"
        "\tplay_frames += count;\n"
        "\tif (play_frames / ANNIBALE_AUDIO_RATE >= play_said + 5u) {\n"
        "\t\tplay_said = play_frames / ANNIBALE_AUDIO_RATE;\n"
        "\t\tprintf(\"annibale-audio: %u s played, %u frames a write, peak %u, sink %d\\n\", play_said, count,\n"
        "\t\t    loudest, audio_sink != NULL);\n"
        "\t}\n"
        "\tlck_mtx_lock(&audio_lock);\n\tif (!rec_fed && !rec_mic) {\n\t\taudio_record(frames, count);\n\t}\n",
    )


def patch_iris_trace(upstream_drivers: Path) -> None:
    """Does anything reach /dev/annibale-iris once a video plays?

    The boot that carried vpu35_4v.mbn registered the avc1/hvc1/hev1 decoders, and a Safari
    playback afterwards left the driver with no session and no log of its own. Log the first
    ioctls, with the caller, so one playback says whether VideoToolbox ever opened a decode
    session here or the frames never arrived at this device at all.
    """
    iris = upstream_drivers / "annibale_iris.c"
    replace_once(
        iris,
        "iris_dev_ioctl(dev_t dev __unused, u_long cmd, caddr_t data, int flags __unused, struct proc *p)\n{\n",
        "iris_dev_ioctl(dev_t dev __unused, u_long cmd, caddr_t data, int flags __unused, struct proc *p)\n{\n"
        "\tstatic uint32_t ioctls;\n\n"
        "\tif (++ioctls <= 16 || (ioctls % 64u) == 0) {\n"
        "\t\tiris_say(\"ioctl %#lx from pid %d (%u so far)\\n\", (unsigned long)cmd, iris_caller_pid(p), ioctls);\n"
        "\t}\n\n",
    )


def patch_night_shift(iokit: Path) -> None:
    """Colour temperature: the row writer looks every pixel up in a table.

    Two sources feed that table. Boot-arg fb_night=K is a tint of our own, made from seven
    reference temperatures. Selector 17 is the table iOS hands the display client (a 12-byte
    header and three channels of 512 16-bit entries, 3084 bytes in all) -- what Night Shift
    pushes; selector 27 reads it back. The lookup happens where a row is copied out of the
    surface, never on the panel buffer itself: that buffer is write-combined and a read of it
    costs about a microsecond a pixel, which is what made the first cut of this patch crawl
    (51 ms a frame, from 17).
    """
    rows = iokit / "MiniFramebufferRows.inc"
    replace_once(
        rows,
        "\treturn at < 0 ? 0 : at > (in - 1) * 256 ? (in - 1) * 256 : at;\n}\n",
        "\treturn at < 0 ? 0 : at > (in - 1) * 256 ? (in - 1) * 256 : at;\n}\n"
        "\n"
        "/*\n"
        " * A table per channel, 256 entries of packed colour, applied to pixels still in ordinary\n"
        " * memory. fb_night=K builds one from a temperature; the system's own (Night Shift) arrives\n"
        " * in the colour table of selector 17 and replaces it. 0 and no table: the picture as it is.\n"
        " */\n"
        "static TUNABLE(uint32_t, gNight, \"fb_night\", 0);\n"
        "static uint32_t night_r[256], night_g[256], night_b[256];\n"
        "static uint32_t night_built;\n"
        "static uint8_t night_table[12 + 3 * 1024];\n"
        "static uint32_t night_table_valid;\n"
        "static uint32_t night_live;\n"
        "static uint32_t night_requested;\n"
        "\n"
        "static void\n"
        "night_build_kelvin(uint32_t kelvin)\n"
        "{\n"
        "\tstatic const int32_t tints[][4] = {\n"
        "\t\t{ 6600, 255, 255, 255 },\n"
        "\t\t{ 5000, 255, 233, 200 },\n"
        "\t\t{ 4200, 255, 214, 170 },\n"
        "\t\t{ 3400, 255, 193, 137 },\n"
        "\t\t{ 2700, 255, 172, 100 },\n"
        "\t\t{ 2200, 255, 152, 72 },\n"
        "\t\t{ 1900, 255, 138, 51 },\n"
        "\t};\n"
        "\tint32_t r = 255, g = 255, b = 255;\n"
        "\n"
        "\tif (kelvin >= 6600u) {\n"
        "\t\tkelvin = 6600;\n"
        "\t}\n"
        "\tif (kelvin <= 1900u) {\n"
        "\t\tkelvin = 1900;\n"
        "\t}\n"
        "\tfor (unsigned i = 0; i + 1 < sizeof(tints) / sizeof(tints[0]); i++) {\n"
        "\t\tint32_t span, up;\n"
        "\n"
        "\t\tif ((int32_t) kelvin > tints[i][0] || (int32_t) kelvin < tints[i + 1][0]) {\n"
        "\t\t\tcontinue;\n"
        "\t\t}\n"
        "\t\tspan = tints[i][0] - tints[i + 1][0];\n"
        "\t\tup = (int32_t) kelvin - tints[i + 1][0];\n"
        "\t\tr = tints[i + 1][1] + (tints[i][1] - tints[i + 1][1]) * up / span;\n"
        "\t\tg = tints[i + 1][2] + (tints[i][2] - tints[i + 1][2]) * up / span;\n"
        "\t\tb = tints[i + 1][3] + (tints[i][3] - tints[i + 1][3]) * up / span;\n"
        "\t\tbreak;\n"
        "\t}\n"
        "\tfor (uint32_t i = 0; i < 256; i++) {\n"
        "\t\tnight_r[i] = (uint32_t) ((int32_t) i * r / 255) << 16;\n"
        "\t\tnight_g[i] = (uint32_t) ((int32_t) i * g / 255) << 8;\n"
        "\t\tnight_b[i] = (uint32_t) ((int32_t) i * b / 255);\n"
        "\t}\n"
        "\tnight_built = kelvin;\n"
        "\tIOLog(\"MiniIOMobileFramebuffer: night: %u K, gains %d %d %d of 255\\n\", kelvin, r, g, b);\n"
        "}\n"
        "\n"
        "/*\n"
        " * The tint the system asks for at run time (0 = none). iOS 26 never pushes one through the\n"
        " * panel's table, so the client that follows Night Shift calls this through block 78.\n"
        " */\n"
        "void\n"
        "fb_night_set_kelvin(uint32_t kelvin)\n"
        "{\n"
        "\tif (kelvin != 0 && kelvin < 1900u) {\n"
        "\t\tkelvin = 1900u;\n"
        "\t}\n"
        "\tif (kelvin == night_requested) {\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tnight_requested = kelvin;\n"
        "\tnight_built = 0;\n"
        "\tnight_live = 0;\n"
        "\tIOLog(\"MiniIOMobileFramebuffer: night: asked for %u K\\n\", kelvin);\n"
        "}\n"
        "\n"
        "/*\n"
        " * The system's table, sampled down to the 256 levels the picture has: entry i of the panel\n"
        " * table is 16 bits, ours 8. A table that never leaves 255 is 8-bit wide already.\n"
        " */\n"
        "static void\n"
        "night_build_table(void)\n"
        "{\n"
        "\tuint32_t peak = 0, shift, seen[3][3], hdr[3];\n"
        "\n"
        "\tfor (unsigned i = 0; i < 3; i++) {\n"
        "\t\thdr[i] = (uint32_t) night_table[i * 4] | ((uint32_t) night_table[i * 4 + 1] << 8) |\n"
        "\t\t    ((uint32_t) night_table[i * 4 + 2] << 16) | ((uint32_t) night_table[i * 4 + 3] << 24);\n"
        "\t}\n"
        "\n"
        "\tfor (unsigned c = 0; c < 3; c++) {\n"
        "\t\tconst uint8_t * blk = night_table + 12 + c * 1024;\n"
        "\n"
        "\t\tfor (unsigned i = 0; i < 512; i++) {\n"
        "\t\t\tuint32_t v = (uint32_t) blk[i * 2] | ((uint32_t) blk[i * 2 + 1] << 8);\n"
        "\n"
        "\t\t\tpeak = v > peak ? v : peak;\n"
        "\t\t}\n"
        "\t}\n"
        "\tif (peak == 0) {\n"
        "\t\t/* an empty table is no table: it would make the picture black, not warm. */\n"
        "\t\tnight_table_valid = 0;\n"
        "\t\tnight_live = 0;\n"
        "\t\tnight_built = 0;\n"
        "\t\tIOLog(\"MiniIOMobileFramebuffer: night: the table is empty, the picture as it is\\n\");\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tshift = peak > 0xffu ? 8 : 0;\n"
        "\tfor (unsigned c = 0; c < 3; c++) {\n"
        "\t\tconst uint8_t * blk = night_table + 12 + c * 1024;\n"
        "\t\tuint32_t * lvl = c == 0 ? night_r : c == 1 ? night_g : night_b;\n"
        "\n"
        "\t\tfor (unsigned i = 0; i < 256; i++) {\n"
        "\t\t\tuint32_t at = (i * 511u) / 255u;\n"
        "\t\t\tuint32_t v = (uint32_t) blk[at * 2] | ((uint32_t) blk[at * 2 + 1] << 8);\n"
        "\n"
        "\t\t\tv = shift != 0 ? v >> 8 : v;\n"
        "\t\t\tlvl[i] = v << (c == 0 ? 16 : c == 1 ? 8 : 0);\n"
        "\t\t}\n"
        "\t\tseen[c][0] = ((uint32_t) blk[0] | ((uint32_t) blk[1] << 8)) >> shift;\n"
        "\t\tseen[c][1] = ((uint32_t) blk[510] | ((uint32_t) blk[511] << 8)) >> shift;\n"
        "\t\tseen[c][2] = ((uint32_t) blk[1022] | ((uint32_t) blk[1023] << 8)) >> shift;\n"
        "\t}\n"
        "\tnight_built = 0x80000000u;\n"
        "\tIOLog(\"MiniIOMobileFramebuffer: night: table header %08x %08x %08x, peak %u, %u-bit\\n\",\n"
        "\t    hdr[0], hdr[1], hdr[2], peak, shift != 0 ? 16u : 8u);\n"
        "\tIOLog(\"MiniIOMobileFramebuffer: night: R %u..%u..%u G %u..%u..%u B %u..%u..%u (0, 255, 511)\"\n"
        "\t    \"\\n\", seen[0][0], seen[0][1], seen[0][2], seen[1][0], seen[1][1], seen[1][2],\n"
        "\t    seen[2][0], seen[2][1], seen[2][2]);\n"
        "}\n"
        "\n"
        "void\n"
        "fb_night_set_table(const uint8_t * bytes, uint32_t size)\n"
        "{\n"
        "\tif (bytes == NULL || size < sizeof(night_table)) {\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tmemcpy(night_table, bytes, sizeof(night_table));\n"
        "\tnight_table_valid = 1;\n"
        "\tnight_built = 0;\n"
        "\tnight_live = 0;\n"
        "\tIOLog(\"MiniIOMobileFramebuffer: night: the system's table arrived, %u bytes\\n\", size);\n"
        "}\n"
        "\n"
        "/*\n"
        " * What we have not been given yet: an identity ramp, so that a client which reads the table\n"
        " * to adjust it hands back the picture it found instead of a black panel.\n"
        " */\n"
        "void\n"
        "fb_night_get_table(uint8_t * bytes)\n"
        "{\n"
        "\tif (night_table_valid != 0) {\n"
        "\t\tmemcpy(bytes, night_table, sizeof(night_table));\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tbzero(bytes, sizeof(night_table));\n"
        "\tfor (unsigned c = 0; c < 3; c++) {\n"
        "\t\tuint8_t * blk = bytes + 12 + c * 1024;\n"
        "\n"
        "\t\tfor (unsigned i = 0; i < 512; i++) {\n"
        "\t\t\tuint32_t v = (i * 65535u) / 511u;\n"
        "\n"
        "\t\t\tblk[i * 2] = (uint8_t) (v & 0xffu);\n"
        "\t\t\tblk[i * 2 + 1] = (uint8_t) (v >> 8);\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
        "\n"
        "static bool\n"
        "night_is_on(void)\n"
        "{\n"
        "\tif (night_requested != 0) {\n"
        "\t\t/* dodge: a temperature asked for at run time outranks whatever table the system left,\n"
        "\t\t * and the table this system leaves is the unchanged one, so the tint never showed. */\n"
        "\t\tif (night_built != night_requested) {\n"
        "\t\t\tnight_build_kelvin(night_requested);\n"
        "\t\t}\n"
        "\t\tnight_live = 1;\n"
        "\t\treturn true;\n"
        "\t}\n"
        "\tif (night_table_valid != 0) {\n"
        "\t\tif (night_built != 0x80000000u) {\n"
        "\t\t\tnight_build_table();\n"
        "\t\t}\n"
        "\t\tnight_live = 1;\n"
        "\t\treturn true;\n"
        "\t}\n"
        "\tuint32_t want = night_requested != 0 ? night_requested : gNight;\n"
        "\n"
        "\tif (want == 0) {\n"
        "\t\tnight_live = 0;\n"
        "\t\treturn false;\n"
        "\t}\n"
        "\tif (night_built != want) {\n"
        "\t\tnight_build_kelvin(want);\n"
        "\t}\n"
        "\tnight_live = 1;\n"
        "\treturn true;\n"
        "}\n"
        "\n"
        "static inline uint32_t\n"
        "night_px(uint32_t p)\n"
        "{\n"
        "\treturn (p & 0xff000000u) | night_r[(p >> 16) & 0xffu] | night_g[(p >> 8) & 0xffu] |\n"
        "\t    night_b[p & 0xffu];\n"
        "}\n",
    )
    # drawRows: the tables are made once a frame, not once a pixel.
    replace_once(
        rows,
        "\tbool is_l10r = job->pixelFormat == FOURCC('l', '1', '0', 'r');\n",
        "\tbool is_l10r = job->pixelFormat == FOURCC('l', '1', '0', 'r');\n"
        "\n"
        "\t(void) night_is_on();\n",
    )
    # the unscaled row: looked up as it is copied out of the surface
    replace_once(
        rows,
        "\t\t\t\tfor (int32_t x = 0; x < sw; x++) {\n"
        "\t\t\t\t\tout[px0 + x] = l10r_to_bgra(srcRow[x]);\n"
        "\t\t\t\t}\n"
        "\t\t\t} else {\n"
        "\t\t\t\tmemcpy(out + px0, pixels + (size_t) (sy + r) * stride + (size_t) sx * 4, (size_t) sw * 4);\n"
        "\t\t\t}\n",
        "\t\t\t\tfor (int32_t x = 0; x < sw; x++) {\n"
        "\t\t\t\t\tout[px0 + x] = night_live ? night_px(l10r_to_bgra(srcRow[x])) : l10r_to_bgra(srcRow[x]);\n"
        "\t\t\t\t}\n"
        "\t\t\t} else if (night_live) {\n"
        "\t\t\t\tconst uint32_t * srcRow = (const uint32_t *) (pixels + (size_t) (sy + r) * stride) + sx;\n"
        "\n"
        "\t\t\t\tfor (int32_t x = 0; x < sw; x++) {\n"
        "\t\t\t\t\tout[px0 + x] = night_px(srcRow[x]);\n"
        "\t\t\t\t}\n"
        "\t\t\t} else {\n"
        "\t\t\t\tmemcpy(out + px0, pixels + (size_t) (sy + r) * stride + (size_t) sx * 4, (size_t) sw * 4);\n"
        "\t\t\t}\n",
    )
    # the scaled row, nearest and l10r
    replace_once(
        rows,
        "\t\t} else if (is_l10r) {\n"
        "\t\t\tfor (int32_t x = cx0; x < cx1; x++) {\n"
        "\t\t\t\tout[x] = l10r_to_bgra(from[fColumn[x]]);\n"
        "\t\t\t}\n"
        "\t\t} else {\n"
        "\t\t\tfor (int32_t x = cx0; x < cx1; x++) {\n"
        "\t\t\t\tout[x] = from[fColumn[x]];\n"
        "\t\t\t}\n"
        "\t\t}\n",
        "\t\t} else if (is_l10r) {\n"
        "\t\t\tfor (int32_t x = cx0; x < cx1; x++) {\n"
        "\t\t\t\tuint32_t p = l10r_to_bgra(from[fColumn[x]]);\n"
        "\n"
        "\t\t\t\tout[x] = night_live ? night_px(p) : p;\n"
        "\t\t\t}\n"
        "\t\t} else {\n"
        "\t\t\tfor (int32_t x = cx0; x < cx1; x++) {\n"
        "\t\t\t\tuint32_t p = from[fColumn[x]];\n"
        "\n"
        "\t\t\t\tout[x] = night_live ? night_px(p) : p;\n"
        "\t\t\t}\n"
        "\t\t}\n",
    )
    # a row drawn aside (the island's) goes to the panel through the same lookup
    replace_once(
        rows,
        "\t\tif (out != to) {\n"
        "\t\t\tmemcpy(to + cx0, out + cx0, (size_t) (cx1 - cx0) * 4);\n"
        "\t\t}\n"
        "\t}\n"
        "}\n",
        "\t\tif (out != to) {\n"
        "\t\t\tif (night_live) {\n"
        "\t\t\t\tfor (int32_t x = cx0; x < cx1; x++) {\n"
        "\t\t\t\t\tto[x] = night_px(out[x]);\n"
        "\t\t\t\t}\n"
        "\t\t\t} else {\n"
        "\t\t\t\tmemcpy(to + cx0, out + cx0, (size_t) (cx1 - cx0) * 4);\n"
        "\t\t\t}\n"
        "\t\t}\n"
        "\t}\n"
        "}\n",
    )
    client = iokit / "MiniFramebufferUserClient.inc"
    replace_once(
        client,
        "\tswitch (selector) {\n\tcase kFBMethodGetDisplaySize:",
        "\t/* dodge: what the picture's colour and the panel's block calls are made of. */\n"
        "\textern void fb_night_set_table(const uint8_t *, uint32_t);\n"
        "\textern void fb_night_get_table(uint8_t *);\n"
        "\textern void fb_night_set_kelvin(uint32_t);\n"
        "\n"
        "\tif (args->structureInputSize >= 512 || args->structureOutputSize >= 512) {\n"
        "\t\tstatic uint32_t big_calls;\n"
        "\n"
        "\t\tif (big_calls < 160) {\n"
        "\t\t\tconst uint32_t * words = (const uint32_t *) args->structureInput;\n"
        "\t\t\tchar procname[32] = \"?\";\n"
        "\n"
        "\t\t\tbig_calls++;\n"
        "\t\t\tproc_selfname(procname, sizeof(procname));\n"
        "\t\t\tIOLog(\"MiniIOMobileFramebuffer: %s[%d] selector %u carries %u in, %u out: %08x %08x %08x %08x\\n\",\n"
        "\t\t\t    procname, proc_selfpid(), selector, args->structureInputSize,\n"
        "\t\t\t    args->structureOutputSize, args->structureInputSize >= 16 ? words[0] : 0,\n"
        "\t\t\t    args->structureInputSize >= 16 ? words[1] : 0,\n"
        "\t\t\t    args->structureInputSize >= 16 ? words[2] : 0,\n"
        "\t\t\t    args->structureInputSize >= 16 ? words[3] : 0);\n"
        "\t\t}\n"
        "\t}\n"
        "\n"
        "\t/*\n"
        "\t * SetBlock (78) is the catch-all that adjusts the panel: its first word names the\n"
        "\t * block. Printed here so that a Night Shift change shows up as a change in one.\n"
        "\t */\n"
        "\tif (selector == 78 && args->structureInputSize >= 16) {\n"
        "\t\tstatic uint32_t block_calls;\n"
        "\n"
        "\t\tif (block_calls < 140) {\n"
        "\t\t\tconst uint32_t * w = (const uint32_t *) args->structureInput;\n"
        "\t\t\tuint32_t n = args->structureInputSize / 4;\n"
        "\t\t\tchar procname[32] = \"?\";\n"
        "\n"
        "\t\t\tblock_calls++;\n"
        "\t\t\tproc_selfname(procname, sizeof(procname));\n"
        "\t\t\tIOLog(\"MiniIOMobileFramebuffer: %s block %u in: %08x %08x %08x %08x %08x %08x %08x %08x\\n\",\n"
        "\t\t\t    procname, args->structureInputSize, w[0], w[1], w[2], w[3],\n"
        "\t\t\t    n > 4 ? w[4] : 0, n > 5 ? w[5] : 0, n > 6 ? w[6] : 0, n > 7 ? w[7] : 0);\n"
        "\t\t}\n"
        "\t}\n"
        "\n"
        "\t/*\n"
        "\t * Block 78, second word 'NSHT': the colour temperature a client asks for, in kelvin\n"
        "\t * (0 turns it off). iOS 26 sends nothing when Night Shift is switched, so the display\n"
        "\t * library reads CoreBrightness itself and hands the value over here.\n"
        "\t */\n"
        "\tif (selector == 78 && args->structureInputSize >= 12) {\n"
        "\t\tconst uint32_t * w = (const uint32_t *) args->structureInput;\n"
        "\n"
        "\t\tif (w[1] == 0x4e534854u) {\n"
        "\t\t\tfb_night_set_kelvin(w[2]);\n"
        "\t\t\tfOwner->fAllChangedSeq = ++fOwner->fRowSeq;\n"
        "\t\t\treturn kIOReturnSuccess;\n"
        "\t\t}\n"
        "\t}\n"
        "\n"
        "\tif (selector == 50 || selector == 55 || selector == 68) {\n"
        "\t\tstatic uint32_t remap_calls;\n"
        "\n"
        "\t\tif (remap_calls < 64) {\n"
        "\t\t\tconst uint32_t * w = (const uint32_t *) args->structureInput;\n"
        "\n"
        "\t\t\tremap_calls++;\n"
        "\t\t\tIOLog(\"MiniIOMobileFramebuffer: remap selector %u: %u in [0x%llx 0x%llx 0x%llx 0x%llx], %u out, \"\n"
        "\t\t\t    \"struct %u in: %08x %08x %08x %08x\\n\", selector, args->scalarInputCount, in[0],\n"
        "\t\t\t    args->scalarInputCount > 1 ? in[1] : 0, args->scalarInputCount > 2 ? in[2] : 0,\n"
        "\t\t\t    args->scalarInputCount > 3 ? in[3] : 0, args->scalarOutputCount, args->structureInputSize,\n"
        "\t\t\t    args->structureInputSize >= 4 ? w[0] : 0, args->structureInputSize >= 8 ? w[1] : 0,\n"
        "\t\t\t    args->structureInputSize >= 12 ? w[2] : 0, args->structureInputSize >= 16 ? w[3] : 0);\n"
        "\t\t}\n"
        "\t}\n"
        "\n"
        "\tswitch (selector) {\n"
        "\tcase 17:                                        /* set the colour table (Night Shift) */\n"
        "\t\tif (args->structureInput == NULL || args->structureInputSize < 12 + 3 * 1024) {\n"
        "\t\t\treturn kIOReturnBadArgument;\n"
        "\t\t}\n"
        "\t\tfb_night_set_table((const uint8_t *) args->structureInput, args->structureInputSize);\n"
        "\t\tfOwner->fAllChangedSeq = ++fOwner->fRowSeq;\n"
        "\t\treturn kIOReturnSuccess;\n"
        "\n"
        "\tcase 27:                                        /* read it back */\n"
        "\t\tif (args->structureOutput == NULL || args->structureOutputSize < 12 + 3 * 1024) {\n"
        "\t\t\treturn kIOReturnBadArgument;\n"
        "\t\t}\n"
        "\t\tbzero(args->structureOutput, args->structureOutputSize);\n"
        "\t\tfb_night_get_table((uint8_t *) args->structureOutput);\n"
        "\t\treturn kIOReturnSuccess;\n"
        "\n"
        "\tcase 57:                                        /* colour remap mode: none, software only */\n"
        "\t\tif (args->scalarOutputCount >= 1) {\n"
        "\t\t\tout[0] = 0;\n"
        "\t\t\targs->scalarOutputCount = 1;\n"
        "\t\t}\n"
        "\t\treturn kIOReturnSuccess;\n"
        "\n"
        "\tcase kFBMethodGetDisplaySize:",
    )


def main() -> int:
    if len(sys.argv) != 2 and not (len(sys.argv) in (4, 6) and sys.argv[2] == "--power-source" and
                                  (len(sys.argv) == 4 or sys.argv[4] == "--speaker-source")):
        print("usage: patch_dodge_kernel.py <upstream-kernel-dir> [--power-source DIR [--speaker-source FILE]]", file=sys.stderr)
        return 2

    repo_root = Path(__file__).resolve().parents[1]
    kdir = Path(sys.argv[1])
    xfiles = kdir / "xnu" / "files"
    upstream_drivers = xfiles / "bsd" / "dev" / "annibale"
    iokit = xfiles / "iokit" / "Kernel"
    patch_ramboot_memory(kdir, repo_root)
    patch_ath12k_quiet(kdir)
    patch_mic_gate(upstream_drivers)
    patch_audio_trace(upstream_drivers)
    patch_reach_trace(upstream_drivers)
    patch_iris_trace(upstream_drivers)
    patch_night_shift(iokit)

    # 0. Copy Synaptics S3910 touch driver and add it to 04-bsd%conf%files.patch
    touch_driver = Path("bsd/dev/dodge/dodge_synaptics.c")
    (xfiles / touch_driver).parent.mkdir(exist_ok=True)
    shutil.copy2(repo_root / "kernel/files" / touch_driver, xfiles / touch_driver)

    files_patch = kdir / "xnu26" / "patches" / "04-bsd%conf%files.patch"
    replace_once(
        files_patch,
        "@@ -108,6 +108,73 @@ bsd/dev/munge.c \t\t\toptional config_requires_u32_munging",
        "@@ -108,6 +108,74 @@ bsd/dev/munge.c \t\t\toptional config_requires_u32_munging",
    )
    replace_once(
        files_patch,
        "+bsd/dev/annibale/annibale_goodix.c\tstandard\n",
        f"+bsd/dev/annibale/annibale_goodix.c\tstandard\n+{touch_driver.as_posix()}\tstandard\n",
    )

    # 1. Platform detection in annibale_input.h & annibale_input.c & GenericARMPE.cpp
    in_h = xfiles / "bsd" / "sys" / "annibale_input.h"
    replace_once(
        in_h,
        """bool annibale_platform_is_annibale(void);
void annibale_input_init(void);
void annibale_virtio_input_init(void);   /* boot-arg virtio_input=1: QEMU's virtio pointer and keyboard */
void annibale_goodix_init(void);         /* boot-arg touchscreen=1: the phone's Goodix touch screen */""",
        """bool annibale_platform_is_annibale(void);
bool platform_is_dodge(void);
bool platform_is_sm8750(void);
void annibale_input_init(void);
void annibale_virtio_input_init(void);   /* boot-arg virtio_input=1: QEMU's virtio pointer and keyboard */
void annibale_goodix_init(void);         /* boot-arg touchscreen=1: the phone's Goodix touch screen */
void dodge_synaptics_init(void);         /* boot-arg synaptics=1: OnePlus 13 Synaptics S3910 touch screen */""",
    )

    in_c = upstream_drivers / "annibale_input.c"
    replace_once(
        in_c,
        """static int8_t is_annibale = -1;

static bool platform_is_annibale(void);

bool
annibale_platform_is_annibale(void)
{
\tif (is_annibale < 0) {
\t\tis_annibale = platform_is_annibale();
\t}
\treturn is_annibale;
}

/* annibale's GIC distributor is at 0x16000000 and its redistributors at 0x16080000
 * (span 0x200000) inside a block that starts at 0x00400000, so its reg entry reads
 * {0x15C00000, 0x10000, 0x15C80000, 0x200000}. Taken from the loader's device tree,
 * so nothing is read from hardware to answer this. */
static bool
platform_is_annibale(void)
{
\tDTEntry entry;
\tconst void *property;
\tunsigned int size;

\tif (SecureDTLookupEntry(NULL, "/arm-io/gic", &entry) != kSuccess ||
\t    SecureDTGetProperty(entry, "reg", &property, &size) != kSuccess || size != 4 * sizeof(uint64_t)) {
\t\treturn false;
\t}
\tconst uint64_t *reg = property;

\treturn pe_arm_get_soc_base_phys() == 0x00400000 && reg[1] == 0x10000 && reg[3] == 0x200000 &&
\t    reg[0] == 0x15C00000 && reg[2] == 0x15C80000;
}""",
        """enum sm8750_board_kind {
\tBOARD_UNKNOWN = -1,
\tBOARD_OTHER = 0,
\tBOARD_REDMI_K90 = 1,
\tBOARD_DODGE = 2,
};

static int8_t cached_board = BOARD_UNKNOWN;

static int8_t
detect_board(void)
{
\tDTEntry entry;
\tconst void *property = NULL;
\tunsigned int size = 0;

\tif (SecureDTLookupEntry(NULL, "/arm-io", &entry) == kSuccess &&
\t    SecureDTGetProperty(entry, "device_type", &property, &size) == kSuccess && property != NULL) {
\t\tif (size == sizeof("dodge") && memcmp(property, "dodge", sizeof("dodge")) == 0) {
\t\t\treturn BOARD_DODGE;
\t\t}
\t\tif (size == sizeof("annibale") && memcmp(property, "annibale", sizeof("annibale")) == 0) {
\t\t\treturn BOARD_REDMI_K90;
\t\t}
\t}
\treturn BOARD_OTHER;
}

static int8_t
current_board(void)
{
\tint8_t b = __atomic_load_n(&cached_board, __ATOMIC_ACQUIRE);

\tif (b == BOARD_UNKNOWN) {
\t\tb = detect_board();
\t\t__atomic_store_n(&cached_board, b, __ATOMIC_RELEASE);
\t}
\treturn b;
}

bool
annibale_platform_is_annibale(void)
{
\treturn current_board() == BOARD_REDMI_K90;
}

bool
platform_is_dodge(void)
{
\treturn current_board() == BOARD_DODGE;
}

bool
platform_is_sm8750(void)
{
\tint8_t b = current_board();

\treturn b == BOARD_REDMI_K90 || b == BOARD_DODGE;
}""",
    )

    replace_once(
        in_c,
        """\tif (annibale_platform_is_annibale()) {
\t\tannibale_cpufreq_init();
\t}
\tannibale_virtio_input_init();
\tannibale_goodix_init();
\tannibale_ufs_init();
\tannibale_net_init();
\tannibale_bt_probe_init();""",
        """\t/* Both boards use SCMI performance domains 0/1 and TSENS2 sensors 1..8 for GX.
\t * Without cpufreq=1/2/3 the initializer returns before mapping any hardware. */
\tif (platform_is_sm8750()) {
\t\tannibale_cpufreq_init();
\t}
\tif (annibale_platform_is_annibale()) {
\t\tannibale_goodix_init();
\t\tannibale_ufs_init();
\t\tannibale_net_init();
\t\tannibale_bt_probe_init();
\t} else if (!platform_is_dodge()) {
\t\tannibale_virtio_input_init();
\t\tannibale_ufs_init();
\t\tannibale_net_init();
\t\tannibale_bt_probe_init();
\t}""",
    )

    # GPU votes are raised by submissions, but only the governor thread lowers
    # them at idle. A failed SCMI handshake must not leave half of that path live.
    freq_c = upstream_drivers / "annibale_cpufreq.c"
    replace_once(
        freq_c,
        "static bool governing;",
        """static bool governing;
static bool dodge_idle_tick_ready;
static bool dodge_screen_off;
static uint64_t dodge_screen_change;
void dodge_panel_power(bool on);

void
dodge_panel_power(bool on)
{
\tif (!os_atomic_load(&dodge_idle_tick_ready, acquire) || mode != 1) return;
\tos_atomic_store(&dodge_screen_change, mach_absolute_time(), relaxed);
\tos_atomic_store(&dodge_screen_off, !on, release);
\tif (on) thread_wakeup((event_t)&touch_at);
}

/* The USB loader and system services can keep a CPU fully occupied even
 * when iOS has stopped drawing. R30 spent entire blank 30 s windows at
 * 2.4 GHz. Apply a second, lower ceiling only during display inactivity.
 * Watch the actual swaps as well: selector 12 can precede the final fade. */
static bool
dodge_panel_quiet(uint64_t now, uint64_t touched)
{
\tstatic uint32_t frames;
\tstatic uint64_t last, motion, recent[2];
\tstatic bool quiet;
\tif (!os_atomic_load(&dodge_idle_tick_ready, acquire) || mode != 1) return false;
\tuint32_t count = os_atomic_load(&annibale_frames_shown, relaxed);
\tbool off = os_atomic_load(&dodge_screen_off, acquire);
\tuint64_t changed = os_atomic_load(&dodge_screen_change, relaxed);
\tif (count != frames || !last) {
\t\t/* R32: SpringBoard submits ten times per second on the static
\t\t * home screen. Four separate swaps in 220 ms, multiple swaps in
\t\t * one tick, or the first swap after a long gap end this slow path.
\t\t * A touch or a wake releases it even before the first swap. */
\t\tuint64_t span = 0, gap = 0;
\t\tif (recent[0]) absolutetime_to_nanoseconds(now - recent[0], &span);
\t\tif (last) absolutetime_to_nanoseconds(now - last, &gap);
\t\tif (!recent[0] || count - frames > 1 || gap >= 500 * NSEC_PER_MSEC ||
\t\t    span <= 220 * NSEC_PER_MSEC) motion = now;
\t\t/* recent[0], recent[1], last are the three most recent samples. */
\t\trecent[0] = recent[1];
\t\trecent[1] = last;
\t\tframes = count;
\t\tlast = now;
\t}
\tuint64_t latest = MAX(last, touched), ns = 0;
\tif (changed > latest) latest = changed;
\tif (now >= latest) absolutetime_to_nanoseconds(now - latest, &ns);
\tbool idle = frames >= 64 && ns >= (off ? 1ULL : 6ULL) * NSEC_PER_SEC;
\tif (!off && frames >= 64 && recent[0] && (quiet || ns < 500 * NSEC_PER_MSEC)) {
\t\tuint64_t busy_until = MAX(motion, touched), slow = 0;
\t\tif (changed > busy_until) busy_until = changed;
\t\tif (now >= busy_until) absolutetime_to_nanoseconds(now - busy_until, &slow);
\t\tidle = slow >= 2ULL * NSEC_PER_SEC;
\t}
\tif (idle != quiet) {
\t\tquiet = idle;
\t\tprintf("dodge: panel idle %u off %u frame %u\\n", (unsigned)idle, (unsigned)off, count);
\t}
\treturn idle;
}""",
    )
    replace_once(freq_c, "\t\tuint32_t boosts = (touched != 0", """\t\tbool panel_idle = dodge_panel_quiet(now, touched);
\t\tuint32_t boosts = (touched != 0""")
    replace_once(freq_c, "\t\t\tif (want > pd->now || pd->limit < pd->now) {",
                 """\t\t\t/* perf_want already applied the thermal limit. Never increase it. */
\t\t\tif (panel_idle) {
\t\t\t\twhile (want && pd->khz[want] > 1410000u) want--;
\t\t\t}
\t\t\tif (want > pd->now || pd->limit < pd->now) {""")
    replace_once(
        freq_c,
        "annibale_gpu_temperature(int32_t *tenths)\n{",
        """annibale_gpu_temperature(int32_t *tenths)
{
\tif (platform_is_dodge() && !os_atomic_load(&dodge_idle_tick_ready, acquire)) {
\t\treturn false;
\t}""",
    )
    replace_once(
        freq_c,
        "\tscmi_doorbell = (volatile uint32_t *)(ml_io_map(SCMI_DOORBELL_PHYS, SCMI_DOORBELL_SIZE) + SCMI_DOORBELL);",
        """\tvm_offset_t doorbell = ml_io_map(SCMI_DOORBELL_PHYS, SCMI_DOORBELL_SIZE);
\tif (scmi_shmem == NULL || doorbell == 0) {
\t\ttell("cpufreq: SCMI mapping unavailable\\n");
\t\treturn;
\t}
\tscmi_doorbell = (volatile uint32_t *)(doorbell + SCMI_DOORBELL);""",
    )
    replace_once(
        freq_c,
        """\tif (kernel_thread_start(governor_thread, NULL, &thread) == KERN_SUCCESS) {
\t\tthread_deallocate(thread);
\t}""",
        """\tif (kernel_thread_start(governor_thread, NULL, &thread) == KERN_SUCCESS) {
\t\tthread_deallocate(thread);
\t\tif (platform_is_dodge()) {
\t\t\tos_atomic_store(&dodge_idle_tick_ready, true, release);
\t\t\ttell("cpufreq: dodge idle tick ready, mode %u\\n", mode);
\t\t}
\t} else if (platform_is_dodge()) {
\t\tgoverning = false;
\t\ttell("cpufreq: dodge idle tick unavailable; keeping GX at boot speed\\n");
\t}""",
    )

    # Warm board cache in GenericARMPE::start() before MiniIOMobileFramebufferStart()
    genpe = iokit / "GenericARMPE.cpp"
    replace_once(
        genpe,
        "bool\nGenericARMPE::start(IOService * provider)\n{\n\tif (!super::start(provider)) {\n\t\treturn false;\n\t}",
        """extern "C" bool platform_is_dodge(void);

bool
GenericARMPE::start(IOService * provider)
{
\tif (!super::start(provider)) {
\t\treturn false;
\t}
\t(void)platform_is_dodge();""",
    )

    # 2. Separate K90 vs dodge init order in annibale_audio.c
    audio_c = upstream_drivers / "annibale_audio.c"
    replace_once(
        audio_c,
        "#include <sys/annibale_audio.h>\n",
        "#include <sys/annibale_audio.h>\n#include <sys/annibale_input.h>\n",
    )
    replace_once(
        audio_c,
        """void
annibale_audio_init(void)
{
\tannibale_reboot_probe();
\tannibale_pon_log();
\tint major = cdevsw_add(-1, &audio_cdevsw);

\tif (major < 0 || devfs_make_node(makedev(major, 0), DEVFS_CHAR, UID_ROOT, GID_WHEEL, 0666, "annibale-audio") == NULL) {
\t\tprintf("annibale-audio: cannot create the device\\n");
\t\treturn;
\t}
\treport_call = thread_call_allocate(audio_report, NULL);
\taudio_recording_init();
\tannibale_virtio_sound_init();
\tannibale_haptic_init();
\tannibale_buttons_init();
\tannibale_battery_init();
\tannibale_torch_init();
\textern void annibale_adsp_init(void);
\textern void annibale_audio_reach_init(void);
\textern void annibale_mic_init(void);
\textern void annibale_camera_init(void);
\textern void annibale_iris_init(void);
\tannibale_adsp_init();
\tannibale_audio_reach_init();
\tannibale_mic_init();
\tannibale_camera_init();
\tannibale_iris_init();
\tmhi_pcie_init();
\tadreno8_init();                   /* boot-arg adreno8=N: the Adreno 830's stepper, on this phone (bsd/dev/adreno8.c) */
\tannibale_outbox_init();            /* boot-arg outbox_mb=N: memory in one piece for kern.annibale.outbox (annibale_threads.c) */
}""",
        """void
annibale_audio_init(void)
{
\textern bool annibale_gpu_accepting(void);
\textern void annibale_adsp_init(void);
\textern void annibale_audio_reach_init(void);
\textern void annibale_mic_init(void);
\textern void annibale_camera_init(void);
\textern void annibale_iris_init(void);
\tint major = cdevsw_add(-1, &audio_cdevsw);

\tif (major >= 0 && devfs_make_node(makedev(major, 0), DEVFS_CHAR, UID_ROOT, GID_WHEEL, 0666, "annibale-audio") != NULL) {
\t\treport_call = thread_call_allocate(audio_report, NULL);
\t\taudio_recording_init();
\t} else {
\t\tprintf("annibale-audio: cannot create the device\\n");
\t}

\tif (platform_is_dodge()) {
\t\t/* OnePlus 13 Phase 1: GPU power bring-up first, then buttons, then S3910 touch. */
\t\tadreno8_init();
\t\tannibale_buttons_init();
\t\tif (annibale_gpu_accepting()) {
\t\t\tdodge_synaptics_init();
\t\t} else {
\t\t\tuint32_t touch_only = 0;
\t\t\tif (PE_parse_boot_argn("synaptics_only", &touch_only, sizeof(touch_only)) && touch_only != 0) {
\t\t\t\tdodge_synaptics_init();
\t\t\t}
\t\t}
\t\tannibale_outbox_init();
\t\tannibale_camera_init();
\t\t/* dodge: the VPU node must exist, or VideoToolbox never offers 'avc1'/'hvc1' and every video falls back to the software decoder. */
\t\tannibale_iris_init();
\t\tannibale_haptic_init();
\t\tmhi_pcie_init();
\t\treturn;
\t}

\tannibale_reboot_probe();
\tannibale_pon_log();
\tannibale_virtio_sound_init();
\tif (annibale_platform_is_annibale()) {
\t\tannibale_haptic_init();
\t\tannibale_buttons_init();
\t\tannibale_battery_init();
\t\tannibale_torch_init();
\t\tannibale_adsp_init();
\t\tannibale_audio_reach_init();
\t\tannibale_mic_init();
\t\tannibale_camera_init();
\t\tannibale_iris_init();
\t\tmhi_pcie_init();
\t\tadreno8_init();
\t}
\tannibale_outbox_init();
}""",
    )

    # 3. Second-line platform guards on K90-only drivers
    goodix_c = upstream_drivers / "annibale_goodix.c"
    replace_once(
        goodix_c,
        "void\nannibale_goodix_init(void)\n{\n\tuint32_t enabled = 0;",
        "void\nannibale_goodix_init(void)\n{\n\tuint32_t enabled = 0;\n\tif (!annibale_platform_is_annibale()) { return; }",
    )

    ufs_c = upstream_drivers / "annibale_ufs.c"
    replace_once(
        ufs_c,
        """annibale_ufs_init(void)
{
\tuint64_t pa = 0, buffer_pa;
\tuint32_t check = 0, made = 0;
\tvm_offset_t base;

\tif (!PE_parse_boot_argn("ufs_shared_pa", &pa, sizeof(pa)) || pa == 0) {""",
        """annibale_ufs_init(void)
{
\tuint64_t pa = 0, buffer_pa;
\tuint32_t check = 0, made = 0;
\tvm_offset_t base;

\tif (platform_is_dodge()) {
\t\treturn;
\t}
\tif (!PE_parse_boot_argn("ufs_shared_pa", &pa, sizeof(pa)) || pa == 0) {""",
    )

    batt_c = upstream_drivers / "annibale_battery.c"
    replace_once(
        batt_c,
        """void
annibale_battery_init(void)
{
\tuint32_t enabled = 0;
\tthread_t thread;
\tDTEntry entry;
\tconst void *property;
\tunsigned size;
\tif (pe_arm_get_soc_base_phys() != 0x400000 ||
\t    SecureDTLookupEntry(NULL, "/arm-io/gic", &entry) != kSuccess ||
\t    SecureDTGetProperty(entry, "reg", &property, &size) != kSuccess || size != 4 * sizeof(uint64_t)) { return; }
\tconst uint64_t *reg = property;
\tif (reg[0] != 0x15c00000 || reg[2] != 0x15c80000 || reg[3] != 0x200000) { return; }""",
        """void
annibale_battery_init(void)
{
\tuint32_t enabled = 0;
\tthread_t thread;
\tif (!annibale_platform_is_annibale()) { return; }""",
    )

    # 4. Shared SM8750 GPU path: annibale_gpu_dispatch.c, AnnibaleGPU.cpp, AnnibaleGPUSubmit.inc, adreno8.c, adreno8_zap.c
    gpu_disp = upstream_drivers / "annibale_gpu_dispatch.c"
    gpu_text = gpu_disp.read_text(encoding="utf-8")
    n_gpu = gpu_text.count("annibale_platform_is_annibale()")
    assert n_gpu >= 20, f"unexpected count in annibale_gpu_dispatch.c: {n_gpu}"
    gpu_disp.write_text(gpu_text.replace("annibale_platform_is_annibale()", "platform_is_sm8750()"), encoding="utf-8")

    gpu_cpp = iokit / "AnnibaleGPU.cpp"
    replace_once(
        gpu_cpp,
        "bool annibale_platform_is_annibale(void);",
        "bool platform_is_sm8750(void);\nbool platform_is_dodge(void);",
    )
    # A child has a state page of its own, but the pixels belong to the parent.
    # Synchronize the same backing that surfaceBuffer() maps into the GPU.
    replace_once(
        gpu_cpp,
        "\t\t\tannibale_gpu_to_memory(surface->kbase + PAGE_SIZE, round_page_64(surface->info.allocSize));",
        """\t\t\tif (platform_is_dodge()) {
\t\t\t\tannibale_gpu_to_memory(surface->kpixels, surface->backingLength);
\t\t\t} else {
\t\t\t\tannibale_gpu_to_memory(surface->kbase + PAGE_SIZE, round_page_64(surface->info.allocSize));
\t\t\t}""",
    )
    replace_once(
        gpu_cpp,
        "\tcase kAnnibaleGPUWorked:\n\t\tif (annibale_platform_is_annibale()) {",
        "\tcase kAnnibaleGPUWorked:\n\t\tif (platform_is_sm8750()) {",
    )

    gpu_sub = iokit / "AnnibaleGPUSubmit.inc"
    sub_text = gpu_sub.read_text(encoding="utf-8")
    assert sub_text.count("annibale_platform_is_annibale()") == 3
    gpu_sub.write_text(sub_text.replace("annibale_platform_is_annibale()", "platform_is_sm8750()"), encoding="utf-8")

    adreno8_c = xfiles / "bsd" / "dev" / "adreno8" / "adreno8.c"
    replace_once(
        adreno8_c,
        '#include "adreno8_zap_private.h"\n',
        '#include "adreno8_zap_private.h"\n#include <sys/annibale_input.h>\n',
    )
    patch_gpu_runtime(xfiles, repo_root)
    replace_once(
        adreno8_c,
        """\tif (!PE_parse_boot_argn("adreno8", &asked, sizeof(asked)) || asked == 0) {
\t\tadreno8_init_done = true;
\t\treturn;
\t}""",
        """\tif (!platform_is_sm8750() || !PE_parse_boot_argn("adreno8", &asked, sizeof(asked)) || asked == 0) {
\t\tadreno8_init_done = true;
\t\treturn;
\t}""",
    )

    zap_c = xfiles / "bsd" / "dev" / "adreno8" / "adreno8_zap.c"
    replace_once(
        zap_c,
        """static vm_offset_t zap_metadata;
static bool zap_attempted, zap_authenticated;

bool
adreno8_zap_ready(void)""",
        """static vm_offset_t zap_metadata;
static bool zap_attempted, zap_authenticated;

/* Naturally aligned writes into WCOMB/device ZAP regions (prevents unaligned abort on OnePlus 13). */
static void
zap_write(vm_offset_t to, const uint8_t *from, size_t size)
{
\tfor (; size >= 8 && (to & 7) == 0; size -= 8, to += 8, from += 8) {
\t\tuint64_t word;
\t\tmemcpy(&word, from, sizeof(word));
\t\t*(volatile uint64_t *)to = word;
\t}
\tfor (; size >= 4 && (to & 3) == 0; size -= 4, to += 4, from += 4) {
\t\tuint32_t word;
\t\tmemcpy(&word, from, sizeof(word));
\t\t*(volatile uint32_t *)to = word;
\t}
\tfor (; size >= 2 && (to & 1) == 0; size -= 2, to += 2, from += 2) {
\t\tuint16_t word;
\t\tmemcpy(&word, from, sizeof(word));
\t\t*(volatile uint16_t *)to = word;
\t}
\twhile (size-- != 0) {
\t\t*(volatile uint8_t *)to++ = *from++;
\t}
}

static void
zap_zero(vm_offset_t to, size_t size)
{
\tstatic const uint64_t zeros[2] = { 0, 0 };

\twhile (size > sizeof(zeros)) {
\t\tsize_t n = size >> 1;
\t\tif (n > sizeof(zeros)) {
\t\t\tn = sizeof(zeros);
\t\t}
\t\tzap_write(to, (const uint8_t *)zeros, n);
\t\tto += n;
\t\tsize -= n;
\t}
\tzap_write(to, (const uint8_t *)zeros, size);
}

bool
adreno8_zap_ready(void)""",
    )
    replace_once(
        zap_c,
        """\tmemcpy((void *)metadata_view, data, image.header_size);
\tmemcpy((void *)(metadata_view + image.header_size), data + image.hash_offset, image.hash_size);""",
        """\tzap_write(metadata_view, data, image.header_size);
\tzap_write(metadata_view + image.header_size, data + image.hash_offset, image.hash_size);""",
    )
    replace_once(
        zap_c,
        """\t\tmemcpy((void *)at, data + segment->file_offset, segment->file_size);
\t\tmemset((void *)(at + segment->file_size), 0, segment->memory_size - segment->file_size);""",
        """\t\tzap_write(at, data + segment->file_offset, segment->file_size);
\t\tzap_zero(at + segment->file_size, segment->memory_size - segment->file_size);""",
    )

    # 5. Buttons adaptation for OnePlus 13 (dodge)
    btn_c = upstream_drivers / "annibale_buttons.c"
    replace_once(
        btn_c,
        "#define ARB_CHNLS_SIZE          0x00010000UL    /* of its 4M: the channels one uses are far under */",
        "#define ARB_CHNLS_SIZE          0x00400000UL    /* full 4M write-side chnls window (covers APID 610+ on dodge) */",
    )
    replace_once(
        btn_c,
        "#define OPC_EXT_READ            13              /* up to four */",
        "#define OPC_EXT_WRITEL          0               /* extended register write long */\n#define OPC_EXT_READ            13              /* up to four */\n#define CH_WDATA0               0x10",
    )
    replace_once(
        btn_c,
        """static struct peripheral pon = { .name = "the PMK8550's power-on block", .ppid = 0x013, .function = 0x13 };
static struct peripheral pin = { .name = "GPIO6 of the PM8550", .ppid = 0x18d, .function = 0x8d };""",
        """static struct peripheral pon = { .name = "the PMK8550's power-on block", .ppid = 0x013, .function = 0x13 };
static struct peripheral pin = { .name = "GPIO6 of the PM8550", .ppid = 0x18d, .function = 0x8d };

static const char *
spmi_write_chnl(const struct peripheral *p, uint8_t reg, uint8_t val)
{
\tvm_offset_t channel;
\tuint64_t start, now, interval;
\tuint32_t status = 0;

\tif (!p->found || !p->exact || p->owner != ARB_SYSTEM || arb_chnls == 0 ||
\t    (uint64_t)(p->channel + 1) * 0x1000UL > ARB_CHNLS_SIZE) {
\t\treturn "channel not writable by EE0";
\t}
\tchannel = arb_chnls + 0x1000UL * p->channel;
\tnanoseconds_to_absolutetime(10000 * (uint64_t)NSEC_PER_USEC, &interval);
\tannibale_spmi_lock();
\twr(channel + CH_WDATA0, val);
\twr(channel + CH_CMD, CMD_OPC(OPC_EXT_WRITEL) | CMD_REG(reg));
\tstart = mach_absolute_time();
\tdo {
\t\tstatus = rd(channel + CH_STATUS);
\t\tnow = mach_absolute_time();
\t} while (!(status & STATUS_DONE) && now - start < interval);
\tannibale_spmi_unlock();
\tif (!(status & STATUS_DONE)) {
\t\treturn "no answer from the arbiter";
\t}
\tif (status & (STATUS_FAILURE | STATUS_DENIED | STATUS_DROPPED)) {
\t\treturn "the write transfer failed";
\t}
\treturn NULL;
}""",
    )
    replace_once(
        btn_c,
        """\t\tif (map == 0 || (((map >> 8) & 0xfff) & 0xff) != p->function) {
\t\t\tcontinue;
\t\t}
\t\tppid = (map >> 8) & 0xfff;
\t\texact = ppid == p->ppid;""",
        """\t\tif (map == 0 || (((map >> 8) & 0xfff) & 0xff) != p->function) {
\t\t\tcontinue;
\t\t}
\t\tppid = (map >> 8) & 0xfff;
\t\texact = ppid == p->ppid;
\t\tif (platform_is_dodge() && !exact) {
\t\t\tcontinue;
\t\t}""",
    )
    replace_once(
        btn_c,
        """    volume_up = { .name = "volume up", .record = ANNIBALE_BUTTON_VOLUME_UP },
    volume_down = { .name = "volume down", .record = ANNIBALE_BUTTON_VOLUME_DOWN };""",
        """    volume_up = { .name = "volume up", .record = ANNIBALE_BUTTON_VOLUME_UP },
    volume_down = { .name = "volume down", .record = ANNIBALE_BUTTON_VOLUME_DOWN };
static struct button *resin_key = &volume_down;
static struct button *gpio_key = &volume_up;""",
    )
    replace_once(
        btn_c,
        """\tif (power.usable || volume_down.usable) {
\t\tproblem = spmi_read(&pon, REG_RT_STATUS, &status, 1);
\t\tif (problem == NULL) {
\t\t\tbutton_look(&power, status & PON_KPDPWR);
\t\t\tbutton_look(&volume_down, status & PON_RESIN);
\t\t} else if (said < 8) {
\t\t\tsaid++;
\t\t\tprintf("buttons: reading %s: %s\\n", pon.name, problem);
\t\t}
\t}
\tif (volume_up.usable) {
\t\tproblem = spmi_read(&pin, REG_RT_STATUS, &status, 1);
\t\tif (problem == NULL) {
\t\t\tbutton_look(&volume_up, !(status & GPIO_LEVEL));       /* the key is active low */
\t\t} else if (said < 8) {
\t\t\tsaid++;
\t\t\tprintf("buttons: reading %s: %s\\n", pin.name, problem);
\t\t}
\t}""",
        """\tif (power.usable || resin_key->usable) {
\t\tproblem = spmi_read(&pon, REG_RT_STATUS, &status, 1);
\t\tif (problem == NULL) {
\t\t\tbutton_look(&power, status & PON_KPDPWR);
\t\t\tbutton_look(resin_key, status & PON_RESIN);
\t\t} else if (said < 8) {
\t\t\tsaid++;
\t\t\tprintf("buttons: reading %s: %s\\n", pon.name, problem);
\t\t}
\t}
\tif (gpio_key->usable) {
\t\tproblem = spmi_read(&pin, REG_RT_STATUS, &status, 1);
\t\tif (problem == NULL) {
\t\t\tbutton_look(gpio_key, !(status & GPIO_LEVEL));       /* the key is active low */
\t\t} else if (said < 8) {
\t\t\tsaid++;
\t\t\tprintf("buttons: reading %s: %s\\n", pin.name, problem);
\t\t}
\t}""",
    )
    replace_once(
        btn_c,
        """\tproblem = spmi_read(&pon, REG_RT_STATUS, r, 8);
\tif (problem == NULL) {
\t\tproblem = spmi_read(&pon, REG_INT_LATCHED, more, 2);
\t}
\tif (problem != NULL) {
\t\tprintf("buttons: %s: %s\\n", pon.name, problem);
\t\treturn;
\t}
\tprintf("buttons: power-on block: status %#x (power %s, volume down %s); interrupts: edge %#x, high %#x, low %#x, "
\t    "enabled %#x, latched %#x, pending %#x\\n", r[0], (r[0] & PON_KPDPWR) ? "HELD" : "released",
\t    (r[0] & PON_RESIN) ? "HELD" : "released", r[REG_INT_SET_TYPE - REG_RT_STATUS], r[REG_INT_POLARITY_HIGH - REG_RT_STATUS],
\t    r[REG_INT_POLARITY_LOW - REG_RT_STATUS], r[REG_INT_ENABLED - REG_RT_STATUS], more[0], more[1]);
\tpower.usable = volume_down.usable = true;
\tpower.last = r[0] & PON_KPDPWR;
\tvolume_down.last = r[0] & PON_RESIN;""",
        """\tif (platform_is_dodge()) {
\t\tproblem = spmi_read(&pon, REG_RT_STATUS, r, 4);
\t\tif (problem == NULL) {
\t\t\tproblem = spmi_read(&pon, REG_RT_STATUS + 4, r + 4, 4);
\t\t}
\t} else {
\t\tproblem = spmi_read(&pon, REG_RT_STATUS, r, 8);
\t}
\tif (problem == NULL) {
\t\tproblem = spmi_read(&pon, REG_INT_LATCHED, more, 2);
\t}
\tif (problem != NULL) {
\t\tprintf("buttons: %s: %s\\n", pon.name, problem);
\t\treturn;
\t}
\tprintf("buttons: power-on block: status %#x (power %s, %s %s); interrupts: edge %#x, high %#x, low %#x, "
\t    "enabled %#x, latched %#x, pending %#x\\n", r[0], (r[0] & PON_KPDPWR) ? "HELD" : "released",
\t    resin_key->name, (r[0] & PON_RESIN) ? "HELD" : "released", r[REG_INT_SET_TYPE - REG_RT_STATUS],
\t    r[REG_INT_POLARITY_HIGH - REG_RT_STATUS], r[REG_INT_POLARITY_LOW - REG_RT_STATUS],
\t    r[REG_INT_ENABLED - REG_RT_STATUS], more[0], more[1]);
\tpower.usable = resin_key->usable = true;
\tpower.last = r[0] & PON_KPDPWR;
\tresin_key->last = r[0] & PON_RESIN;""",
    )
    replace_once(
        btn_c,
        """\tproblem = spmi_read(&pin, GPIO_REG_MODE, c, 8);
\tif (problem == NULL) {
\t\tproblem = spmi_read(&pin, REG_RT_STATUS, &status, 1);
\t}
\tif (problem != NULL) {
\t\tprintf("buttons: %s: %s\\n", pin.name, problem);
\t\treturn;
\t}
\tmode = c[0] & 3;
\tpull = c[GPIO_REG_PULL - GPIO_REG_MODE] & 7;
\tprintf("buttons: volume up's pin: mode %u (%s), supply %u, pull %u (%s), %s; registers 0x40.. = %02x %02x %02x %02x %02x %02x "
\t    "%02x %02x; level %s\\n", mode, mode == 0 ? "input" : mode == 1 ? "output" : mode == 2 ? "input and output" : "analog",
\t    c[GPIO_REG_SUPPLY - GPIO_REG_MODE] & 7, pull, pull < 4 ? "up" : pull == 4 ? "down" : "none",
\t    (c[GPIO_REG_ENABLE - GPIO_REG_MODE] & 0x80) ? "enabled" : "DISABLED", c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7],
\t    (status & GPIO_LEVEL) ? "high (released)" : "LOW (held)");
\tif (mode != 0 || pull >= 4 || !(c[GPIO_REG_ENABLE - GPIO_REG_MODE] & 0x80)) {
\t\tprintf("buttons: volume up's pin is not an enabled input with a pull-up. Making it one is a write to the PMIC, "
\t\t    "which this driver does not do: volume up is left alone\\n");
\t\treturn;
\t}
\tvolume_up.usable = true;
\tvolume_up.last = !(status & GPIO_LEVEL);""",
        """\tmemset(c, 0, sizeof(c));
\tif (platform_is_dodge()) {
\t\tproblem = spmi_read(&pin, GPIO_REG_MODE, c, 4);
\t\tif (problem == NULL) {
\t\t\tproblem = spmi_read(&pin, GPIO_REG_ENABLE, &c[GPIO_REG_ENABLE - GPIO_REG_MODE], 1);
\t\t}
\t} else {
\t\tproblem = spmi_read(&pin, GPIO_REG_MODE, c, 8);
\t}
\tif (problem == NULL) {
\t\tproblem = spmi_read(&pin, REG_RT_STATUS, &status, 1);
\t}
\tif (problem != NULL) {
\t\tprintf("buttons: %s: %s\\n", pin.name, problem);
\t\treturn;
\t}
\tmode = c[0] & 3;
\tpull = c[GPIO_REG_PULL - GPIO_REG_MODE] & 7;
\tprintf("buttons: %s's pin: mode %u (%s), supply %u, pull %u (%s), %s; registers 0x40.. = %02x %02x %02x %02x %02x %02x "
\t    "%02x %02x; level %s\\n", gpio_key->name, mode,
\t    mode == 0 ? "input" : mode == 1 ? "output" : mode == 2 ? "input and output" : "analog",
\t    c[GPIO_REG_SUPPLY - GPIO_REG_MODE] & 7, pull, pull < 4 ? "up" : pull == 4 ? "down" : "none",
\t    (c[GPIO_REG_ENABLE - GPIO_REG_MODE] & 0x80) ? "enabled" : "DISABLED", c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7],
\t    (status & GPIO_LEVEL) ? "high (released)" : "LOW (held)");
\tif (mode != 0 || pull >= 4 || !(c[GPIO_REG_ENABLE - GPIO_REG_MODE] & 0x80)) {
\t\tif (!platform_is_dodge()) {
\t\t\tprintf("buttons: %s's pin is not an enabled input with a pull-up. Making it one is a write to the PMIC, "
\t\t\t    "which this driver does not do: %s is left alone\\n", gpio_key->name, gpio_key->name);
\t\t\treturn;
\t\t}
\t\tprintf("buttons: dodge %s pin not configured -- configuring exact EE0 channel\\n", gpio_key->name);
\t\tif ((mode != 0 && (problem = spmi_write_chnl(&pin, GPIO_REG_MODE, 0x00)) != NULL) ||
\t\t    ((c[GPIO_REG_SUPPLY - GPIO_REG_MODE] & 7) != 1 && (problem = spmi_write_chnl(&pin, GPIO_REG_SUPPLY, 0x01)) != NULL) ||
\t\t    (pull >= 4 && (problem = spmi_write_chnl(&pin, GPIO_REG_PULL, 0x00)) != NULL) ||
\t\t    ((problem = spmi_write_chnl(&pin, GPIO_REG_ENABLE, 0x80)) != NULL)) {
\t\t\tprintf("buttons: setting dodge pin failed: %s\\n", problem);
\t\t\treturn;
\t\t}
\t\tif ((problem = spmi_read(&pin, GPIO_REG_MODE, c, 4)) != NULL ||
\t\t    (problem = spmi_read(&pin, GPIO_REG_ENABLE, &c[GPIO_REG_ENABLE - GPIO_REG_MODE], 1)) != NULL ||
\t\t    (problem = spmi_read(&pin, REG_RT_STATUS, &status, 1)) != NULL) {
\t\t\tprintf("buttons: re-reading dodge pin failed: %s\\n", problem);
\t\t\treturn;
\t\t}
\t\tmode = c[0] & 3;
\t\tpull = c[GPIO_REG_PULL - GPIO_REG_MODE] & 7;
\t\tif (mode != 0 || pull >= 4 || !(c[GPIO_REG_ENABLE - GPIO_REG_MODE] & 0x80)) {
\t\t\tprintf("buttons: dodge pin still invalid after write: left alone\\n");
\t\t\treturn;
\t\t}
\t}
\tgpio_key->usable = true;
\tgpio_key->last = !(status & GPIO_LEVEL);""",
    )
    replace_once(
        btn_c,
        """\tif (!power.usable && !volume_up.usable) {
\t\tprintf("buttons: nothing that can be read: no buttons\\n");
\t\tgoto out;
\t}""",
        """\tif (!power.usable && !volume_up.usable && !volume_down.usable) {
\t\tprintf("buttons: nothing that can be read: no buttons\\n");
\t\tgoto out;
\t}""",
    )
    replace_once(
        btn_c,
        """void
annibale_buttons_init(void)
{
\tuint32_t enabled = 0, steps = 5;
\tthread_t thread;

\t/* only with buttons=1: a phone at hand, somebody to press; the POCO X5 Pro driver starts on the
\t * same boot-arg and stops itself at the arbiter's version, as this one does if it is not 7 */
\tif (!PE_parse_boot_argn("buttons", &enabled, sizeof(enabled)) || enabled == 0) {
\t\treturn;
\t}""",
        """void
annibale_buttons_init(void)
{
\tuint32_t enabled = 0, steps = 5;
\tthread_t thread;

\tif (!platform_is_sm8750()) {
\t\treturn;
\t}
\tif (platform_is_dodge()) {
\t\tresin_key = &volume_up;
\t\tgpio_key = &volume_down;
\t} else {
\t\tresin_key = &volume_down;
\t\tgpio_key = &volume_up;
\t}
\t/* only with buttons=1: a phone at hand, somebody to press; the POCO X5 Pro driver starts on the
\t * same boot-arg and stops itself at the arbiter's version, as this one does if it is not 7 */
\tif (!PE_parse_boot_argn("buttons", &enabled, sizeof(enabled)) || enabled == 0) {
\t\treturn;
\t}""",
    )

    # 6. Display: MiniIOMobileFramebuffer.cpp, MiniFramebufferFlip.inc, MiniFramebufferUserClient.inc
    fb_cpp = iokit / "MiniIOMobileFramebuffer.cpp"
    replace_once(
        fb_cpp,
        'extern "C" void annibale_touch_display_power(bool on);  /* bsd/dev/annibale/annibale_goodix.c */',
        'extern "C" void annibale_touch_display_power(bool on);  /* bsd/dev/annibale/annibale_goodix.c */\nextern "C" bool annibale_platform_is_annibale(void);\nextern "C" bool platform_is_dodge(void);',
    )
    replace_once(
        fb_cpp,
        """\tfWidth = gFBWidth ? gFBWidth : fPanelWidth;
\tfHeight = gFBHeight ? gFBHeight : fPanelHeight;
\tif (gFBScale != 0 && gFBScale != kFBDefaultScale) {""",
        """\tuint32_t explicitW = 0, explicitH = 0;
\tif (platform_is_dodge()) {
\t\tbool hasW = PE_parse_boot_argn("fbwidth", &explicitW, sizeof(explicitW)) && explicitW != 0;
\t\tbool hasH = PE_parse_boot_argn("fbheight", &explicitH, sizeof(explicitH)) && explicitH != 0;
\t\tfWidth = hasW ? explicitW : fPanelWidth;
\t\tfHeight = hasH ? explicitH : fPanelHeight;
\t} else {
\t\tfWidth = gFBWidth ? gFBWidth : fPanelWidth;
\t\tfHeight = gFBHeight ? gFBHeight : fPanelHeight;
\t}
\tif (!platform_is_dodge() && gFBScale != 0 && gFBScale != kFBDefaultScale) {""",
    )

    patch_native_display(iokit, repo_root)

    replace_once(iokit / "MiniIOMobileFramebuffer.cpp", 'extern "C" void annibale_touch_display_power(bool on);',
                 'extern "C" void dodge_panel_power(bool on);\nextern "C" void annibale_touch_display_power(bool on);')
    uc_inc = iokit / "MiniFramebufferUserClient.inc"
    replace_once(
        uc_inc,
        """\tcase kFBMethodRequestPowerChange:
\t\tif (args->scalarInputCount == 1 && in[0] <= 1) {
\t\t\tannibale_touch_display_power(in[0] == 1);
\t\t}""",
        """\tcase kFBMethodRequestPowerChange:
\t\tif (args->scalarInputCount == 1 && in[0] <= 1) {
\t\t\tif (annibale_platform_is_annibale()) {
\t\t\t\tannibale_touch_display_power(in[0] == 1);
\t\t\t} else if (platform_is_dodge() && DodgeAdaptiveRefreshRequested()) {
\t\t\t\tdodge_panel_power(in[0] == 1);
\t\t\t}
\t\t}""",
    )

    for name in ("dodge_haptic.h", "dodge_haptic.inc", "dodge_camera_probe.inc",
                 "dodge_camera_board.inc", "dodge_camera_mode.inc", "dodge_camera_receiver.inc",
                 "dodge_camera_burst.inc", "dodge_camera_rail.h", "dodge_camera_link.inc",
                 "dodge_camera_link.h", "dodge_camera_fabric.inc", "dodge_camera_frame.h",
                 "dodge_camera_dma.inc", "dodge_camera_writer.inc", "dodge_camera_video.inc",
                 "dodge_camera_preview.inc"):
        shutil.copy2(repo_root / "kernel/files/bsd/dev/dodge" / name, upstream_drivers / name)
    haptic = upstream_drivers / "annibale_haptic.c"
    replace_once(haptic, "void\nannibale_haptic_init(void)\n{", """#include "dodge_haptic.inc"

void
annibale_haptic_init(void)
{
\tif (platform_is_dodge()) {
\t\tdh_init();
\t\treturn;
\t}""")
    replace_once(haptic, "void\nannibale_haptic_quiesce(void)\n{", """void
annibale_haptic_quiesce(void)
{
\tif (dh_mode) {
\t\tdh_quiesce();
\t\treturn;
\t}""")
    # PJZ110 owns a translated frame slot and its own pins. Do not run
    # the reference board's lens, MCLK4 or GPIO teardown on loader return.
    replace_once(upstream_drivers / "annibale_camera.c",
                 "bool\nannibale_camera_return_quiesce(void)\n{",
                 """static volatile bool dc_board_held;
bool
annibale_camera_return_quiesce(void)
{
\tif (platform_is_dodge()) return !dc_board_held;""")
    replace_once(upstream_drivers / "annibale_camera.c",
                 "void\nannibale_camera_init(void)\n{\n\tstatic bool initialized = false;",
                 """#include "dodge_camera_board.inc"

void
annibale_camera_init(void)
{
\tstatic bool initialized = false;
\tif (platform_is_dodge()) {
\t\tuint32_t identify = 0;
\t\tif (!initialized && PE_parse_boot_argn("dodge_camera_id", &identify, sizeof(identify)) && identify == 1) {
\t\t\tinitialized = true;
\t\t\tdodge_camera_identify();
\t\t}
\t\treturn;
\t}""")
    patch_interactive_clocks(xfiles / "bsd")
    patch_dodge_perf.patch(xfiles, repo_root, replace_once)
    patch_radio(kdir, repo_root)
    if len(sys.argv) >= 4:
        patch_power(kdir, Path(sys.argv[3]))
    if len(sys.argv) == 6:
        patch_sound(kdir, repo_root, Path(sys.argv[5]))
    platform = iokit / "GenericARMPE.cpp"
    replace_once(platform, "static long gBootEpoch;", 'extern "C" bool platform_is_dodge(void);\nstatic long gBootEpoch;')
    replace_once(platform, "\tif (epoch != 0) {", """\t/* USB tests have no mounted persist partition. Firmware RTC reports
\t * 2018 on this board. Accept an explicit, bounded host UTC at boot. */
\tuint64_t utc = 0;
\tif (platform_is_dodge() && PE_parse_boot_argn("dodge_utc", &utc, sizeof(utc)) &&
\t    utc >= 1700000000ull && utc < 4102444800ull) {
\t\tepoch = utc;
\t\tIOLog("dodge: RAM boot UTC %llu\\n", (unsigned long long)utc);
\t}
\tif (epoch != 0) {""")
    print("patch_dodge_kernel.py: OnePlus 13 kernel patches applied cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
