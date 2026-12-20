/* 23G90, V57 artwork on a 1440 x 3168 OnePlus 13, four pixels per point. */
#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>
#import <QuartzCore/QuartzCore.h>
#import <UIKit/UIKit.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <mach-o/dyld.h>
#include <mach/mach.h>
#include <math.h>
#include <objc/runtime.h>
#include <objc/message.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/sysctl.h>
#include <unistd.h>

/*
 * Night Shift, carried by hand.
 *
 * iOS 26 never tells the display driver about it: with the switch on and the slider anywhere the
 * framebuffer sees no call at all (measured over two boots), so the panel keeps its untouched
 * colour. CoreBrightness is where the switch and the strength actually live, so backboardd reads
 * them here and hands the driver a colour temperature through block 78, whose second word 'NSHT'
 * the kernel patch answers. The driver then tints as it copies rows out of the surface.
 */
typedef unsigned int dodge_io_t;
typedef unsigned int dodge_kern_t;

static dodge_io_t night_connection;

static void
night_send(uint32_t kelvin)
{
	static void *iokit;
	static void *(*matching)(const char *);
	static dodge_io_t (*get_matching)(dodge_io_t, void *);
	static dodge_kern_t (*open_service)(dodge_io_t, unsigned int, unsigned int, dodge_io_t *);
	static dodge_kern_t (*call_struct)(dodge_io_t, unsigned int, const void *, size_t, void *, size_t *);
	static dodge_kern_t (*release)(dodge_io_t);

	if (iokit == NULL) {
		iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW);
		if (iokit == NULL) return;
		matching = (void *(*)(const char *))dlsym(iokit, "IOServiceMatching");
		get_matching = (dodge_io_t (*)(dodge_io_t, void *))dlsym(iokit, "IOServiceGetMatchingService");
		open_service = (dodge_kern_t (*)(dodge_io_t, unsigned int, unsigned int, dodge_io_t *))
		    dlsym(iokit, "IOServiceOpen");
		call_struct = (dodge_kern_t (*)(dodge_io_t, unsigned int, const void *, size_t, void *, size_t *))
		    dlsym(iokit, "IOConnectCallStructMethod");
		release = (dodge_kern_t (*)(dodge_io_t))dlsym(iokit, "IOObjectRelease");
		if (!matching || !get_matching || !open_service || !call_struct || !release) return;
	}
	if (night_connection == 0) {
		void *name = matching("IOMobileFramebuffer");
		if (name == NULL) return;
		dodge_io_t service = get_matching(0, name);
		if (service == 0) return;
		if (open_service(service, mach_task_self(), 0, &night_connection) != 0) night_connection = 0;
		release(service);
		if (night_connection == 0) return;
	}
	struct {
		uint32_t block;
		uint32_t magic;
		uint32_t kelvin;
	} request = { 1, 0x4e534854u, kelvin };

	call_struct(night_connection, 78, &request, sizeof(request), NULL, NULL);
}

static void *
night_watch(void *unused)
{
	(void)unused;
	dlopen("/System/Library/PrivateFrameworks/CoreBrightness.framework/CoreBrightness", RTLD_NOW);
	Class type = objc_getClass("CBBlueLightClient");
	if (type == Nil) {
		printf("night watch: CoreBrightness has no CBBlueLightClient\n");
		return NULL;
	}
	id client = ((id (*)(id, SEL))objc_msgSend)(((id (*)(id, SEL))objc_msgSend)((id)type,
	    sel_registerName("alloc")), sel_registerName("init"));
	if (client == nil) {
		printf("night watch: no client\n");
		return NULL;
	}
	SEL status_sel = sel_registerName("getBlueLightStatus:");
	SEL strength_sel = sel_registerName("getStrength:");
	bool has_status = [client respondsToSelector:status_sel];
	bool has_strength = [client respondsToSelector:strength_sel];

	printf("night watch: status=%d strength=%d\n", (int)has_status, (int)has_strength);
	uint32_t last = 0xffffffffu;
	for (;;) {
		sleep(1);
		int32_t status[10] = { 0 };
		float strength = 0.5f;
		bool asked = false;

		if (has_status) {
			asked = ((BOOL (*)(id, SEL, void *))objc_msgSend)(client, status_sel, status) ? true : false;
		}
		if (has_strength) {
			((BOOL (*)(id, SEL, float *))objc_msgSend)(client, strength_sel, &strength);
		}
		bool on = asked && (status[0] & 0xff) != 0;
		if (strength < 0.0f) strength = 0.0f;
		if (strength > 1.0f) strength = 1.0f;
		uint32_t kelvin = on ? (uint32_t)(6500.0f - 3800.0f * strength) : 0u;

		if (kelvin != last) {
			last = kelvin;
			night_send(kelvin);
			printf("night watch: %s %.2f -> %u K (status %d %d %d)\n", on ? "on" : "off",
			    strength, kelvin, status[0], status[1], status[3]);
		}
	}
	return NULL;
}

static void
night_watch_start(void)
{
	pthread_t thread;

	if (pthread_create(&thread, NULL, night_watch, NULL) == 0) {
		pthread_detach(thread);
	}
}

@protocol DodgeScreen <NSObject>
- (BOOL)_isEmbeddedScreen;
- (CGFloat)_scale;
@end

@protocol DodgeOnboarding <NSObject>
- (NSUInteger)type;
- (NSUInteger)templateTypeForBoundsWidth:(CGFloat)width;
- (UIView *)headerView;
- (UITableView *)tableView;
- (void)setForceCenterAlignment:(BOOL)center;
@end

@protocol DodgeWorkspace <NSObject>
+ (id)sharedInstanceIfExists;
- (id)suppressSystemApertureCompletelyWithReason:(NSString *)reason;
@end

@protocol DodgeLeaf <NSObject>
- (NSString *)leafIdentifier;
@end

/* The first three doubles go to ISImageDescriptor's initWithSize:scale:.
 * Preserve both the point size and the final field of SBIconImageInfo. */
typedef struct { CGSize size; CGFloat scale, inset; } IconInfo;
typedef Class (*Provider)(id, SEL, id<DodgeScreen>, id);
typedef CGImageRef (*Logo)(id, SEL, const char *, int, int);
typedef id (*Artwork)(id, SEL, IconInfo, id, id, NSUInteger);

enum { SystemBar, AppBar, ProgressLogo, CalendarLayer, CalendarImage, LeafLayer, LeafImage,
    IslandScene, IslandHidden, SystemLayout, AppLayout, SystemBattery, AppBattery,
    ProgressClass, ScreenTemplate, JoinInsets, JoinHeader, JoinLayout, JoinKeyboard, JoinReady,
    SystemReused, AppReused, TodayCleanup, TodayUpdate, TodayCells, TodayExpired, TodayReused,
    HomePages, StackLeaving, StackHidden, StackDecision, StackKeep, StackReturning,
    HomeEntering, HomeLeaving, HomePrefetch, HomeReused, HomeSkipped,
    LaunchChild, LaunchChildReady, HomeGridUpdate, HomeGridHeld, HomeGridReused,
    HomeGridPrimed, HomeStackHeld, HomeStackReused, GridContent, ProfileStack,
    HomeBoundary, HomeGridDrop, ControlShape, ControlHeld, ControlReused, ControlExpired,
    HomeRest, HomeVisibility, HomeReprimed, ProfileMode, ProfileStatus, ProfilePause,
    ProfilePanel, ProfilePages, ProfileModule, ProfileOverlay, ProfileHost, ProfileCover,
    GridEnumeration, TodayBatch, HomeBatch,
    ProfileActive, ProfileAnimation, ProfilePanelState, ProfileCoverSetup, ProfileAppearance, ProfileGesture,
    ControlLoaded, ControlLayout, ProfileHeader, ProfileProvider, ProfileBarInit, ProfilePageAppear,
    ProfileAdditive, ProfileTransition, ProfileCoverActive, ProfileClock, ProfileClockElement, ProfileFooter,
    ProfilePocket, ProfileMetrics, ProfileBarItems, ProfileChildren,
    ProfileClockLayout, ProfileClockFrames, ProfileClockAdaptive, ProfileClockCompact,
    ProfileClockSubtitle, ProfileClockWidth, ProfileClockMax, ProfileClockAlpha, ProfileClockRect,
    ControlBarInit, ControlBarTaken, ProfileScene, ProfileFlush, TurnReady,
    HomeProvider, SnapshotRequest, SnapshotInvalidate, SnapshotRender, SnapshotPrimed, SnapshotSkipped,
    DateSubtitle, DateAlternate, DateTemplateLookup, DateUsed, Count };
static IMP original[Count];
static bool springboard, backboard, preferences, suppress, ready;
static bool profile_grids, warm_switcher, reuse_date;
static unsigned shift = 10;

static void
note_once(unsigned slot, const char *what)
{
	static unsigned sent[Count];
	if (__atomic_exchange_n(&sent[slot], 1, __ATOMIC_RELAXED)) return;
	char line[160];
	snprintf(line, sizeof(line), "dodge-display: %s %s", getprogname(), what);
	sysctlbyname("kern.annibale.say", NULL, NULL, line, strlen(line) + 1);
}

/* R18: keep the original provider choice. Only a missing 1440px match
 * needs a fallback. The stock scene must exist before workspace startup. */
static Class
provider(unsigned slot, id self, SEL cmd, id<DodgeScreen> screen, id info)
{
	Class result = ((Provider)original[slot])(self, cmd, screen, info);
	if (result || ![screen respondsToSelector:@selector(_isEmbeddedScreen)] ||
	    ![screen respondsToSelector:@selector(_scale)] ||
	    ![screen _isEmbeddedScreen] || [screen _scale] != 4) return result;
	const char *name = slot == SystemBar ? "STUIStatusBarVisualProvider_DynamicSplitMedium" :
	    "_UIStatusBarVisualProvider_DynamicSplitMedium";
	result = objc_lookUpClass(name);
	if (result) note_once(slot, name);
	return result;
}

static Class system_bar(id self, SEL cmd, id<DodgeScreen> screen, id info)
{
	return provider(SystemBar, self, cmd, screen, info);
}

static Class app_bar(id self, SEL cmd, id<DodgeScreen> screen, id info)
{
	return provider(AppBar, self, cmd, screen, info);
}

#include "dodge_compact_layout.inc"

/* Keep the R19 vertical offset for the .402 single-hole panel. */
static void
layout_bar(unsigned slot, UIView *bar, SEL cmd)
{
	((void (*)(id, SEL))original[slot])(bar, cmd);
	if (springboard && !ready) return;
	CALayer *layer = [bar layer];
	CGSize size = [bar bounds].size;
	if (!layer) return;
	CATransform3D offset = CATransform3DMakeTranslation(0, shift, 0);
	bool portrait = size.width == 360 && size.height >= 19 && size.height <= 65;
	if (portrait) align_existing_region((UIView<DodgeStatus> *)bar, slot == SystemLayout ? SystemReused : AppReused);
	CATransform3D current = layer.sublayerTransform;
	if (!CATransform3DIsIdentity(current) && !CATransform3DEqualToTransform(current, offset)) return;
	CATransform3D next = portrait ? offset : CATransform3DIdentity;
	if (!CATransform3DEqualToTransform(current, next)) {
		[CATransaction begin];
		[CATransaction setDisableActions:YES];
		layer.sublayerTransform = next;
		[CATransaction commit];
	}
	if (portrait) note_once(slot, slot == SystemLayout ? "system single hole 76x160" : "app single hole 76x160");
}

#include "dodge_turns.inc"

static void system_layout(UIView *self, SEL cmd) { timed_bar_layout(SystemLayout, self, cmd); }
static void app_layout(UIView *self, SEL cmd) { timed_bar_layout(AppLayout, self, cmd); }

/* Retain a native suppression assertion only after the main workspace
 * exists. Do not skip either scene or replace SBApplication capabilities. */
static id suppression;
static void
after_workspace(id<DodgeWorkspace> controller, unsigned attempt)
{
	Class<DodgeWorkspace> cls = (Class<DodgeWorkspace>)objc_lookUpClass("SBMainWorkspace");
	if (!cls || !class_getClassMethod(cls, @selector(sharedInstanceIfExists)) || ![cls sharedInstanceIfExists]) {
		if (attempt < 80) dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 500 * NSEC_PER_MSEC),
		    dispatch_get_main_queue(), ^{ after_workspace(controller, attempt + 1); });
		return;
	}
	ready = true;
	if (!suppress || suppression) return;
	SEL sel = @selector(suppressSystemApertureCompletelyWithReason:);
	Method method = class_getInstanceMethod(object_getClass(controller), sel);
	if (!method || strcmp(method_getTypeEncoding(method), "@24@0:8@16")) return;
	suppression = [[controller suppressSystemApertureCompletelyWithReason:@"OnePlus13SingleHole"] retain];
	if (suppression) note_once(IslandHidden, "aperture suppressed after workspace");
}

static void single_hole_scene(id self, SEL cmd, id config)
{
	((void (*)(id, SEL, id))original[IslandScene])(self, cmd, config);
	note_once(IslandScene, "native aperture scene created");
	dispatch_after(dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC), dispatch_get_main_queue(),
	    ^{ after_workspace(self, 0); });
}

/* ProgressUI 23G90 uses the same D5x art for classes 30, 31, 36, 37
 * and 39. Only supply the compact class when Gestalt has no answer. */
static int
progress_class(id self, SEL cmd)
{
	int value = ((int (*)(id, SEL))original[ProgressClass])(self, cmd);
	if (value != -1) return value;
	note_once(ProgressClass, "compact ProgressUI class 30");
	return 30;
}

static CGImageRef
logo(id self, SEL cmd, const char *name, int scale, int height)
{
	/* ProgressUI constructs literal @Nx PNG paths. The V57 bundle ends at
	 * @3x; let ProgressUI handle suffixes, decoding and image ownership. */
	if (scale == 4 && name && (!strcmp(name, "apple-logo") || !strcmp(name, "apple-logo-black") ||
	    !strcmp(name, "apple-logo-d5x") || !strcmp(name, "apple-logo-black-d5x"))) {
		scale = 3;
		note_once(ProgressLogo, "ProgressUI logo: V57 @3x");
	}
	return ((Logo)original[ProgressLogo])(self, cmd, name, scale, height);
}

static id
artwork(unsigned slot, id self, SEL cmd, IconInfo info, id traits, id context, NSUInteger options)
{
	if (info.scale == 4) {
		bool calendar = slot == CalendarLayer || slot == CalendarImage;
		NSString *leaf = !calendar && [(id<DodgeLeaf>)self respondsToSelector:@selector(leafIdentifier)] ?
		    [(id<DodgeLeaf>)self leafIdentifier] : nil;
		if (calendar || ([leaf isKindOfClass:[NSString class]] &&
		    [leaf hasPrefix:@"com.apple.application-icon.clock.base"])) {
			info.scale = 3;
			note_once(slot, calendar ? "Calendar art: V57 @3x" : "Clock face: V57 @3x");
		}
	}
	return ((Artwork)original[slot])(self, cmd, info, traits, context, options);
}

#define ART_ENTRY(fn, slot) \
	static id fn(id obj, SEL cmd, IconInfo info, id traits, id context, NSUInteger options) \
	{ return artwork(slot, obj, cmd, info, traits, context, options); }
ART_ENTRY(calendar_layer, CalendarLayer)
ART_ENTRY(calendar_image, CalendarImage)
ART_ENTRY(leaf_layer, LeafLayer)
ART_ENTRY(leaf_image, LeafImage)
#undef ART_ENTRY

static void
install(unsigned slot, const char *name, bool class_method, const char *selector,
    const char *signature, IMP replacement)
{
	if (original[slot]) return;
	Class cls = objc_lookUpClass(name);
	if (!cls) return;
	if (class_method) cls = object_getClass(cls);
	SEL sel = sel_registerName(selector);
	Method method = class_getInstanceMethod(cls, sel);
	/* Do not replace an inherited method or guess an ABI on a different build. */
	if (!method || method == class_getInstanceMethod(class_getSuperclass(cls), sel)) return;
	const char *type = method_getTypeEncoding(method);
	if (!type || strcmp(type, signature)) return;
	original[slot] = method_getImplementation(method);
	method_setImplementation(method, replacement);
}

#include "dodge_today.inc"

static void
image_added(const struct mach_header *header, intptr_t slide)
{
	(void)header;
	(void)slide;
	if (backboard) {
		install(ProgressClass, "PUIEnvironment", false, "mainScreenClass", "i16@0:8", (IMP)progress_class);
		install(ProgressLogo, "PUIProgressWindow", false, "_createImageWithName:scale:displayHeight:",
		    "^{CGImage=}32@0:8r*16i24i28", (IMP)logo);
		return;
	}
	const char *bar = "visualProviderSubclassForScreen:visualProviderInfo:";
	const char *axis = "constraintsForDisplayItems:layoutGuides:inContainerItem:axis:";
	const char *axis_type = "@48@0:8@16@24@32q40";
	install(AppBar, "_UIStatusBarVisualProvider_iOS", true, bar, "#32@0:8@16@24", (IMP)app_bar);
	install(AppLayout, "_UIStatusBar", false, "layoutSubviews", "v16@0:8", (IMP)app_layout);
	install(AppBattery, "_UIStatusBarRegionAxisSquishyLayout", false, axis, axis_type, (IMP)app_constraints);
	install(SystemBattery, "STUIStatusBarRegionAxisSquishyLayout", false, axis, axis_type, (IMP)system_constraints);
	install(SystemBar, "STUIStatusBarVisualProvider_iOS", true, bar, "#32@0:8@16@24", (IMP)system_bar);
	install(SystemLayout, "STUIStatusBar", false, "layoutSubviews", "v16@0:8", (IMP)system_layout);
	install(ScreenTemplate, "OBDevice", false, "templateType", "Q16@0:8", (IMP)screen_template);
	if (preferences) {
		install(JoinInsets, "OBBaseWelcomeController", false, "insetsForTemplateType:",
		    "{NSDirectionalEdgeInsets=dddd}24@0:8Q16", (IMP)join_insets);
		install(JoinHeader, "WFOtherNetworkViewController", false, "viewDidLoad", "v16@0:8", (IMP)join_header);
		install(JoinLayout, "OBTableWelcomeController", false, "viewDidLayoutSubviews", "v16@0:8", (IMP)join_layout);
		install(JoinKeyboard, "WFOtherNetworkViewController", false, "keyboardShown:", "v24@0:8@16", (IMP)join_keyboard);
		if (original[ScreenTemplate] && original[JoinInsets] && original[JoinHeader] &&
		    original[JoinLayout] && original[JoinKeyboard]) note_once(JoinReady, "Wi-Fi sheet adapters ready");
	}
	if (!springboard) return;
	install_today();
	install(IslandScene, "SBSystemApertureController", false, "createHighLevelWindowSceneWithDisplayConfiguration:",
	    "v24@0:8@16", (IMP)single_hole_scene);
	const char *layer = "makeIconLayerWithInfo:traitCollection:context:options:";
	const char *image = "makeIconImageWithInfo:traitCollection:context:options:";
	const char *signature = "@72@0:8{SBIconImageInfo={CGSize=dd}dd}16@48@56Q64";
	install(CalendarLayer, "SBHCalendarApplicationIcon", false, layer, signature, (IMP)calendar_layer);
	install(CalendarImage, "SBHCalendarApplicationIcon", false, image, signature, (IMP)calendar_image);
	install(LeafLayer, "SBLeafIcon", false, layer, signature, (IMP)leaf_layer);
	install(LeafImage, "SBLeafIcon", false, image, signature, (IMP)leaf_image);
}

static bool
display_arg(const char *args, const char *token)
{
	size_t n = strlen(token);
	for (const char *p = args; (p = strstr(p, token)); p += n)
		if ((p == args || p[-1] == ' ') && (!p[n] || p[n] == ' ')) return true;
	return false;
}

__attribute__((constructor)) static void
dodge_display_start(void)
{
	const char *name = getprogname();
	if (!name) return;
	char args[1024] = "";
	size_t size = sizeof(args);
	if (sysctlbyname("kern.bootargs", args, &size, NULL, 0)) return;
	args[sizeof(args) - 1] = 0;
	if (!display_arg(args, "dodge_ui_scale=4")) return;
	springboard = !strcmp(name, "SpringBoard");
	bool timed = display_arg(args, "dodge_timing=1") && display_arg(args, "dodge_gestures=1");
	profile_grids = springboard && timed && display_arg(args, "xfm_log=1");
	/* Userland-only A/B. The plain timed group has no PaperBoard hooks. */
	warm_switcher = springboard && timed && display_arg(args, "dodge_perf=15") &&
	    display_arg(args, "dodge_direct=1") && display_arg(args, "batt_dsp=4");
	reuse_date = springboard && timed && display_arg(args, "dodge_perf=17") &&
	    display_arg(args, "dodge_direct=1") && display_arg(args, "batt_dsp=4");
	backboard = !strcmp(name, "backboardd");
	preferences = !strcmp(name, "Preferences");
	if (backboard) night_watch_start();
	if ((springboard || preferences) && timed && display_arg(args, "xfm_log=1") &&
	    display_arg(args, "gpu_tl=1") && display_arg(args, "gpu_log=1")) {
		turn_role = springboard ? 1 : 2;
		dispatch_async(dispatch_get_main_queue(), ^{ install_turn_observers(); });
	}
	suppress = !strstr(args, "dodge_keep_aperture=1");
	const char *dy = strstr(args, "dodge_status_y=");
	if (dy) {
		unsigned value = (unsigned)strtoul(dy + strlen("dodge_status_y="), NULL, 10);
		if (value <= 16) shift = value;
	}
	_dyld_register_func_for_add_image(image_added);
}
