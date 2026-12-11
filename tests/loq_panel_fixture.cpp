#include <cassert>
#include <cstdint>
#include <cstring>
#include <cstdio>
#include <initializer_list>

using NvU8 = uint8_t;
using NvU16 = uint16_t;
using NvU32 = uint32_t;
using UInt8 = uint8_t;
using UInt16 = uint16_t;
using UInt32 = uint32_t;
using UInt64 = uint64_t;
using IOReturn = int;
constexpr int kIOReturnSuccess = 0, kIOReturnNoMemory = -1;
constexpr bool NV_TRUE = true;
int trueValue;
int *kOSBooleanTrue = &trueValue;

bool deepIdle = false;
UInt32 bootS3Fix = 1, bootLoqS3 = 0;
bool refuseMux0x11 = false, refuseMuxAll = false;
bool acpiPresent = true, lcdPresent = true, hasDmmpDlrp = true, hasLrst = true;
UInt32 muxPad = 0x10002, resetPad = 0x10003, mode = 2, route = 2, reset = 2;
int muxWrites = 0, resetWrites = 0;

struct OSObject {
    UInt32 value = 0;
    const char *str = nullptr;
    virtual void release() { delete this; }
    virtual ~OSObject() = default;
};
struct OSString : OSObject {
    explicit OSString(const char *s) { str = s; }
    const char *getCStringNoCopy() const { return str; }
};
struct OSNumber {
    static OSObject *withNumber(UInt32 n, int) {
        auto *o = new OSObject();
        o->value = n;
        return o;
    }
};
struct IORegistryPlane {};
static IORegistryPlane gAcpiPlaneInstance;

struct OSIterator {
    int idx = 0;
    struct IORegistryEntry *items[4] = {};
    int count = 0;
    IORegistryEntry *getNextObject() { return idx < count ? items[idx++] : nullptr; }
    void release() { delete this; }
};

struct IORegistryEntry : OSObject {
    static IORegistryEntry *fromPath(const char *);
    static const IORegistryPlane *getPlane(const char *name) {
        return !strcmp(name, "IOACPIPlane") ? &gAcpiPlaneInstance : nullptr;
    }
    void retain() {}
    void release() override {}
};

struct IOACPIPlatformDevice : IORegistryEntry {
    bool isGpu = false;
    UInt64 adr = 0xffffffff8000a450ULL;
    OSIterator *getChildIterator(const IORegistryPlane *plane) {
        if (!plane || !isGpu) return nullptr;
        auto *it = new OSIterator();
        if (lcdPresent) {
            it->items[it->count++] = IORegistryEntry::fromPath("LCD0");
        }
        return it;
    }
    int validateObject(const char *name) {
        if (!strcmp(name, "DMMP") || !strcmp(name, "DLRP"))
            return (isGpu && hasDmmpDlrp) ? 0 : -2;
        if (!strcmp(name, "LRST"))
            return (!isGpu && hasLrst) ? 0 : -2;
        if (!strcmp(name, "MXDM") || !strcmp(name, "MXDS"))
            return !isGpu ? 0 : -2;
        return -2;
    }
    int evaluateInteger(const char *name, UInt64 *out) {
        assert(!strcmp(name, "_ADR"));
        *out = adr;
        return 0;
    }
    int evaluateInteger(const char *name, UInt32 *out, OSObject **param = nullptr, int = 0) {
        if (!strcmp(name, "DMMP")) { if (!hasDmmpDlrp) return -2; *out = muxPad; }
        else if (!strcmp(name, "DLRP")) { if (!hasDmmpDlrp) return -2; *out = resetPad; }
        else if (!strcmp(name, "MXDM")) { assert(!(*param)->value); *out = mode; }
        else if (!strcmp(name, "LRST")) { if (!hasLrst) return -2; assert(!(*param)->value); *out = reset; }
        else if (!strcmp(name, "MXDS")) {
            UInt32 arg = (*param)->value;
            if (arg) {
                ++muxWrites;
                if (refuseMuxAll) return -2;
                if (arg == 0x11 && refuseMux0x11) return -2;
                route = 2;
                *out = 1;
            } else {
                *out = route;
            }
        } else return -2;
        return 0;
    }
    int evaluateObject(const char *name, void *, OSObject **param, int) {
        assert(!strcmp(name, "LRST"));
        if (!hasLrst) return -2;
        assert((*param)->value == 1 || (*param)->value == 2);
        ++resetWrites;
        reset = (*param)->value;
        return 0;
    }
};

IORegistryEntry *IORegistryEntry::fromPath(const char *path) {
    static IOACPIPlatformDevice gpu, lcd;
    gpu.isGpu = true;
    lcd.isGpu = false;
    if (!strcmp(path, "LCD0")) return lcdPresent ? &lcd : nullptr;
    if (strstr(path, "PEGP") || strstr(path, "PEG1")) return acpiPresent ? &gpu : nullptr;
    return nullptr;
}

#define OSDynamicCast(type, object) dynamic_cast<type*>(object)
#define OSSafeReleaseNULL(entry) do { if (entry) { entry->release(); entry = nullptr; } } while (0)
#define LOG(...) do {} while (0)

bool PE_parse_boot_argn(const char *key, UInt32 *value, unsigned) {
    if (!strcmp(key, "nvrms3fix")) { *value = bootS3Fix; return bootS3Fix != 0; }
    if (!strcmp(key, "nvrmloqs3")) { *value = bootLoqS3; return bootLoqS3 != 0; }
    return false;
}

struct PCIFixture {
    UInt16 vendor = 0x10de;
    UInt16 configRead16(int off) const { return off == 0 ? vendor : 0; }
    OSObject *copyProperty(const char *key) const {
        if (!strcmp(key, "acpi-path") && acpiPresent) {
            return new OSString("IOACPIPlane:/_SB/PC00/PEG1@10000/PEGP@0");
        }
        return nullptr;
    }
} pci;

struct RootFixture {
    int *getProperty(const char *) { return deepIdle ? kOSBooleanTrue : nullptr; }
} root;

struct nvrm_dpy_rec {
    bool internal;
    unsigned handle;
    unsigned edidSize;
    NvU8 edid[2048];
};
struct NvKmsKapiDynamicDisplayParams {
    unsigned handle;
    bool connected, overrideEdid, forceConnected;
    struct { NvU16 bufferSize; NvU8 buffer[2048]; } edid;
};
static void nvu_zero(void *data, size_t size) { std::memset(data, 0, size); }
static void nvu_copy(void *dst, const void *src, size_t size) { std::memcpy(dst, src, size); }

// S3_PANEL_STATE
// EDID_RESTORE_IMPLEMENTATION

struct NVRM {
    S3PanelState fS3PanelState;
    PCIFixture *fPCI = &pci;
    RootFixture *getPMRootDomain() const { return &root; }
    bool nvrmS3FixEnabled() const;
    IOACPIPlatformDevice *findPanelMuxDevice(IOACPIPlatformDevice **outGpuAcpi);
    void saveS3PanelState();
    void restoreS3PanelState();
};
// S3_PANEL_IMPLEMENTATION

static void testEdidRestore() {
    auto makeValidEdid = [](NvU8 m0, NvU8 m1) {
        nvrm_dpy_rec d{false, 0x800, 256, {0, 255, 255, 255, 255, 255, 255, 0, m0, m1}};
        d.edid[126] = 1;
        NvU8 sum = 0;
        for (unsigned i = 0; i < 127; ++i) sum += d.edid[i];
        d.edid[127] = static_cast<NvU8>(-sum);
        return d;
    };
    NvKmsKapiDynamicDisplayParams fallback{0x800, true, false, false, {128, {}}};
    fallback.edid.buffer[8] = 0x3a;
    fallback.edid.buffer[9] = 0xc4;

    // External DP/HDMI desktop display (internal=false) AND internal eDP laptop display both recover!
    for (bool internalFlag : {false, true}) {
        nvrm_dpy_rec d = makeValidEdid(0x06, 0xaf);
        d.internal = internalFlag;
        auto cur = fallback;
        assert(nvrmRestoreDisplayEdid(d, &cur));
        assert(cur.overrideEdid && cur.edid.bufferSize == 256);
        assert(!nvrmRestoreDisplayEdid(d, &cur)); // already restored, don't loop
    }

    // Disconnected or handle mismatch or corrupted checksum rejected
    auto d = makeValidEdid(0x06, 0xaf);
    auto cur = fallback; cur.connected = false;
    assert(!nvrmRestoreDisplayEdid(d, &cur));
    cur = fallback; cur.handle = 0x100;
    assert(!nvrmRestoreDisplayEdid(d, &cur));
    d.edid[255] = 1; cur = fallback;
    assert(!nvrmRestoreDisplayEdid(d, &cur));
}

int main() {
    NVRM d;

    // 1. LOQ / Legion MUX (DMMP + DLRP + MXDS 0x11 + LRST)
    d.saveS3PanelState();
    route = reset = 1;
    d.restoreS3PanelState();
    assert(muxWrites == 1 && resetWrites == 1 && route == 2 && reset == 2);
    d.restoreS3PanelState();
    assert(muxWrites == 1 && resetWrites == 1);

    // 2. Generic OEM MUX without DMMP/DLRP/LRST, where MXDS(0x11) fails and MXDS(0x12) recovers
    hasDmmpDlrp = false;
    hasLrst = false;
    refuseMux0x11 = true;
    mode = 2; route = 2;
    d.saveS3PanelState();
    route = 1;
    d.restoreS3PanelState();
    assert(route == 2 && muxWrites == 3 && resetWrites == 1); // tried 0x11 (fail), then 0x12 (ok)
    refuseMux0x11 = false;

    // 3. Machine without iGPU / no ACPI MUX (desktop or dGPU-only laptop) -> clean safe no-op
    lcdPresent = false;
    d.saveS3PanelState();
    assert(d.fS3PanelState.muxDevice == nullptr);
    d.restoreS3PanelState();
    assert(muxWrites == 3);
    lcdPresent = true;

    // 4. Legacy boot-arg nvrmloqs3=1 still activates when nvrms3fix is absent
    bootS3Fix = 0; bootLoqS3 = 1;
    hasDmmpDlrp = true; hasLrst = true;
    route = 2; reset = 2;
    d.saveS3PanelState();
    assert(d.fS3PanelState.muxDevice != nullptr);
    d.restoreS3PanelState();
    bootS3Fix = 1; bootLoqS3 = 0;

    // 5. Mode mismatch ignores restore
    d.saveS3PanelState();
    route = reset = 1;
    mode = 4;
    d.restoreS3PanelState();
    assert(muxWrites == 3 && resetWrites == 1);
    mode = 2;

    // 6. Both MXDS candidates fail -> leaves route unchanged safely
    route = mode = reset = 2;
    d.saveS3PanelState();
    route = reset = 1;
    refuseMuxAll = true;
    d.restoreS3PanelState();
    assert(route == 1);
    refuseMuxAll = false;

    // 7. DMMP pad change aborts restore
    route = reset = 2;
    d.saveS3PanelState();
    route = 1;
    ++muxPad;
    d.restoreS3PanelState();
    assert(route == 1);

    // 8. DLRP == DMMP skips LRST
    route = reset = 2;
    resetPad = muxPad;
    d.saveS3PanelState();
    reset = 1;
    d.restoreS3PanelState();
    assert(reset == 1);
    resetPad = 0x10003;

    // 9. Guards: DeepIdle, missing NVIDIA vendor, both boot-args off
    deepIdle = true; d.saveS3PanelState(); assert(d.fS3PanelState.muxDevice == nullptr); deepIdle = false;
    pci.vendor = 0x8086; d.saveS3PanelState(); assert(d.fS3PanelState.muxDevice == nullptr); pci.vendor = 0x10de;
    bootS3Fix = 0; bootLoqS3 = 0; d.saveS3PanelState(); assert(d.fS3PanelState.muxDevice == nullptr); bootS3Fix = 1;

    // 10. Universal EDID fallback restore
    testEdidRestore();
    puts("Universal S3 wake & EDID restore passed all cases");
}
