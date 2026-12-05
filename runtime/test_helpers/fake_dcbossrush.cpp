#include <windows.h>
#include <wincodec.h>
#include <cstdint>
#include <cstdio>
#include <cstring>

struct FakeDrawCtx {
    const char* fontTxtPath;
    const char* fontPngPath;
    char receivedText[256];
    char fontTxtHead[32768];
    int fontTxtBytes;
    int fontPngHeight;
};

extern "C" __declspec(dllexport) int __stdcall ReadFileFromPlugin(
    const char* path, char* out, int cap) {
    FILE* f = std::fopen(path, "rb");
    if (!f) return -1;
    size_t n = std::fread(out, 1, static_cast<size_t>(cap - 1), f);
    std::fclose(f);
    out[n] = '\0';
    return static_cast<int>(n);
}

extern "C" __declspec(dllexport) int __stdcall DecodePngHeightViaWic(
    const char* utf8Path, char*, int) {
    CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    IWICImagingFactory* fac = nullptr;
    HRESULT hr = CoCreateInstance(
        CLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&fac));
    if (FAILED(hr) || !fac) return -1;
    wchar_t wpath[512] = {};
    MultiByteToWideChar(CP_UTF8, 0, utf8Path, -1, wpath, 512);
    IWICBitmapDecoder* dec = nullptr;
    hr = fac->CreateDecoderFromFilename(
        wpath, nullptr, GENERIC_READ, WICDecodeMetadataCacheOnDemand, &dec);
    int height = -2;
    if (SUCCEEDED(hr) && dec) {
        IWICBitmapFrameDecode* frame = nullptr;
        if (SUCCEEDED(dec->GetFrame(0, &frame)) && frame) {
            UINT w = 0, h = 0;
            if (SUCCEEDED(frame->GetSize(&w, &h))) height = static_cast<int>(h);
            frame->Release();
        }
        dec->Release();
    }
    fac->Release();
    return height;
}

extern "C" __declspec(dllexport) int __stdcall LoadFontViaAddFontResourceExW(
    const char* utf8Path, char*, int) {
    wchar_t wpath[512] = {};
    MultiByteToWideChar(CP_UTF8, 0, utf8Path, -1, wpath, 512);
    int added = AddFontResourceExW(wpath, FR_PRIVATE, nullptr);
    if (added > 0) {
        RemoveFontResourceExW(wpath, FR_PRIVATE, nullptr);
    }
    return added;
}

extern "C" float __fastcall FakeDrawMainBody(FakeDrawCtx* ctx, const char* text) {
    if (!ctx) return -1.0f;
    std::snprintf(ctx->receivedText, sizeof(ctx->receivedText), "%s", text ? text : "");
    if (ctx->fontTxtPath && ctx->fontTxtPath[0]) {
        ctx->fontTxtBytes = ReadFileFromPlugin(ctx->fontTxtPath, ctx->fontTxtHead, sizeof(ctx->fontTxtHead));
    }
    if (ctx->fontPngPath && ctx->fontPngPath[0]) {
        ctx->fontPngHeight = DecodePngHeightViaWic(ctx->fontPngPath, nullptr, 0);
    }
    return 1.0f;
}

// Carries the EXACT 28-byte kSigDcbossrushDrawMain prologue so xinput9_1_0.dll hooks it live!
// Proves BOTH:
// (a) Before Stage 2 fires, first byte is still 0x41 (untouched stock prologue!)
// (b) After Stage 2 fires, Hook_DcbossrushDrawMain translates text AND calling fopen/WIC
//     INSIDE the translated draw call STILL redirects font_00/02/04.{txt,png} via VFS!
extern "C" __declspec(dllexport) __attribute__((naked, noinline)) float __fastcall FakeDrawMainStub(
    void* ctx, const char* text, float x, float y,
    uint64_t a5, uint64_t a6, uint64_t a7, uint64_t a8,
    uint64_t a9, uint64_t a10, uint64_t a11, uint64_t a12) {
    __asm__ __volatile__(
        ".byte 0x41, 0x57\n"                              // push r15
        ".byte 0x41, 0x56\n"                              // push r14
        ".byte 0x41, 0x55\n"                              // push r13
        ".byte 0x41, 0x54\n"                              // push r12
        ".byte 0x55, 0x57, 0x56, 0x53\n"                  // push rbp; push rdi; push rsi; push rbx
        ".byte 0x48, 0x81, 0xEC, 0x48, 0x09, 0x00, 0x00\n"// sub rsp, 0x948
        ".byte 0x0F, 0x29, 0xB4, 0x24, 0xD0, 0x08, 0x00, 0x00\n" // movaps [rsp+0x8d0], xmm6
        ".byte 0x0F, 0x29, 0xBC, 0x24, 0xE0, 0x08, 0x00, 0x00\n" // movaps [rsp+0x8e0], xmm7
        "call FakeDrawMainBody\n"
        ".byte 0x0F, 0x28, 0xB4, 0x24, 0xD0, 0x08, 0x00, 0x00\n" // movaps xmm6, [rsp+0x8d0]
        ".byte 0x0F, 0x28, 0xBC, 0x24, 0xE0, 0x08, 0x00, 0x00\n" // movaps xmm7, [rsp+0x8e0]
        ".byte 0x48, 0x81, 0xC4, 0x48, 0x09, 0x00, 0x00\n"// add rsp, 0x948
        ".byte 0x5B, 0x5E, 0x5F, 0x5D\n"                  // pop rbx; pop rsi; pop rdi; pop rbp
        ".byte 0x41, 0x5C, 0x41, 0x5D, 0x41, 0x5E, 0x41, 0x5F\n" // pop r12..r15
        "ret\n"
    );
}

extern "C" __declspec(dllexport) int __stdcall GetDrawMainFirstByte() {
    auto* p = reinterpret_cast<const uint8_t*>(&FakeDrawMainStub);
    return static_cast<int>(p[0]);
}

extern "C" __declspec(dllexport) int __stdcall InvokeDrawMainAndCheck(
    const char* inputText,
    const char* fontTxtPath,
    const char* fontPngPath,
    char* outReceivedText,
    int outReceivedCap,
    char* outFontTxt,
    int outFontCap,
    int* outPngHeight) {
    FakeDrawCtx ctx{};
    ctx.fontTxtPath = fontTxtPath;
    ctx.fontPngPath = fontPngPath;
    FakeDrawMainStub(&ctx, inputText, 0.0f, 0.0f, 0, 0, 0, 0, 0, 0, 0, 0);
    if (outReceivedText && outReceivedCap > 0) {
        std::snprintf(outReceivedText, static_cast<size_t>(outReceivedCap), "%s", ctx.receivedText);
    }
    if (outFontTxt && outFontCap > 0 && ctx.fontTxtBytes > 0) {
        int copyN = (ctx.fontTxtBytes < outFontCap - 1) ? ctx.fontTxtBytes : (outFontCap - 1);
        std::memcpy(outFontTxt, ctx.fontTxtHead, static_cast<size_t>(copyN));
        outFontTxt[copyN] = '\0';
    }
    if (outPngHeight) *outPngHeight = ctx.fontPngHeight;
    return ctx.fontTxtBytes;
}
