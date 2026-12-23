/* qsvenc: one IDR GOP on Intel Quick Sync (oneVPL, VA-API) with every picture's type and QP forced.
 *
 *   qsvenc <list> <out> src=<raw> w=N h=N depth=8|10 codec=avc|hevc dev=/dev/dri/renderD128 bf=N reorder=N
 *          [fps=N:D sar=N:D prim=N trc=N matrix=N range=0|1 trellis=0|1 aq=S aqclamp=N tu=1..7 fine]
 *
 * src:   decoded pictures, NV12 (8-bit) or P010 (HEVC Main 10) back to back, w x h each, as ffmpeg's rawvideo writes
 *        them: no conversion on the way in, and any picture can be read by any number of passes.
 * list:  the pictures in DECODE order, one line each: <display rank> <I|i|P|B|b> <QP> <src picture, -1 flat grey>
 *        I an IDR, i an I that is not (a sync sample inside the GOP: pictures after it may refer to ones before it),
 *        P, B a B other pictures refer to, b a B nothing refers to. QP is the slice QP (the x264/x265
 *        qpfile scale): for 10-bit the API counts from -12, so 12 is added here. The src picture is the one that
 *        rank shows: frozen and repeated pictures name the same one, so no caller touches a pixel.
 * aq:    AVC only: a per-macroblock QP map around each list QP (qsvaq.h), S the strength (0: none, as without it),
 *        aqclamp the most it moves a block. If the runtime does not keep EnableMBQP the encode runs without it.
 * tu:    TargetUsage 1 (best quality) to 7; unset: 4 (balanced), as always.
 * fine:  AVC only: a list QP may be fractional (27.75): the frame is coded at the nearest whole QP, and the fraction's share of
 *        its macroblocks, spread evenly (qsvfine_map), at the next whole one. Needs EnableMBQP; without it the plain QP.
 * out:   the Annex-B stream, one access unit per picture, in the list's order.
 *
 * The encoder runs in EncodedOrder: it reorders nothing and takes each picture's type from us, so any decode
 * order the list gives comes out.
 *
 * The SPS reorder depth. In EncodedOrder the runtime does not look at the order we submit: it writes the SPS's
 * max_num_reorder_frames (HEVC: sps_max_num_reorder_pics) from GopRefDist and the B-pyramid setting alone
 * (vpl-gpu-rt: 1 with B frames, about log2(GopRefDist) with a pyramid). A decoder that trusts a value below the
 * real depth shows pictures out of order, so the caller passes the real depth (reorder=: the most pictures decoded
 * before one that is shown after it) and the longest B run (bf=); GopRefDist and the pyramid are chosen here so
 * the runtime's value is at least that. A higher value only costs the decoder a frame of delay. The picture order
 * counts come from Data.FrameOrder (the display rank), so the decoder shows the list's ranks in order. mp4stitch
 * reads the SPS and the order counts back (_order_why) and refuses a stream that says otherwise. */
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <string.h>
#include <unistd.h>
#include <va/va.h>
#include <va/va_drm.h>
#include <vpl/mfx.h>
#include "qsvaq.h"

#ifndef ONEVPL_EXPERIMENTAL  /* mfxExtMBQP's fields sit behind it: build with -DONEVPL_EXPERIMENTAL or fail, never drop the map */
#error "qsvenc needs -DONEVPL_EXPERIMENTAL for mfxExtMBQP"
#endif

#define MAXF 100000

static const char *st_name(mfxStatus s) {
    static char b[32];
#define S(x) case x: return #x;
    switch (s) {
    S(MFX_ERR_NONE) S(MFX_ERR_UNKNOWN) S(MFX_ERR_NULL_PTR) S(MFX_ERR_UNSUPPORTED) S(MFX_ERR_MEMORY_ALLOC)
    S(MFX_ERR_NOT_ENOUGH_BUFFER) S(MFX_ERR_INVALID_HANDLE) S(MFX_ERR_LOCK_MEMORY) S(MFX_ERR_NOT_INITIALIZED)
    S(MFX_ERR_NOT_FOUND) S(MFX_ERR_MORE_DATA) S(MFX_ERR_MORE_SURFACE) S(MFX_ERR_ABORTED) S(MFX_ERR_DEVICE_LOST)
    S(MFX_ERR_INCOMPATIBLE_VIDEO_PARAM) S(MFX_ERR_INVALID_VIDEO_PARAM) S(MFX_ERR_UNDEFINED_BEHAVIOR)
    S(MFX_ERR_DEVICE_FAILED) S(MFX_ERR_MORE_BITSTREAM) S(MFX_ERR_GPU_HANG) S(MFX_ERR_REALLOC_SURFACE)
    S(MFX_WRN_IN_EXECUTION) S(MFX_WRN_DEVICE_BUSY) S(MFX_WRN_PARTIAL_ACCELERATION)
    S(MFX_WRN_INCOMPATIBLE_VIDEO_PARAM)
    default: snprintf(b, sizeof b, "mfxStatus %d", (int)s); return b;
    }
#undef S
}
static void die(const char *what, mfxStatus s) {
    fprintf(stderr, "qsvenc: %s%s%s\n", what, s ? ": " : "", s ? st_name(s) : "");
    exit(1);
}
static void need(const char *what, mfxStatus s) { if (s < 0) die(what, s); }

static int W, H, depth = 8;

/* one NV12 or P010 picture (f; NULL: flat grey) into a mapped surface, edges repeated out to the coded size. The
 * source already has the surface's layout, so rows are copied whole. */
static void fill(mfxFrameSurface1 *s, const unsigned char *f) {
    int cw = s->Info.Width, ch = s->Info.Height, pitch = (s->Data.PitchHigh << 16) | s->Data.PitchLow, b = depth > 8 ? 2 : 1;
    const unsigned char *uv = f ? f + (size_t)W * H * b : NULL;
    for (int p = 0; p < 2; p++) {  /* luma, then chroma: W samples a row (chroma: W/2 U V pairs) */
        int rows = p ? ch / 2 : ch, srcrows = p ? H / 2 : H;
        for (int r = 0; r < rows; r++) {
            unsigned char *d = (p ? s->Data.UV : s->Data.Y) + (size_t)r * pitch;
            if (!f) {
                if (b == 1) memset(d, 0x80, cw);
                else for (int c = 0; c < cw; c++) ((mfxU16 *)d)[c] = 0x8000;
                continue;
            }
            memcpy(d, (p ? uv : f) + (size_t)(r < srcrows ? r : srcrows - 1) * W * b, (size_t)W * b);
            if (!p && b == 1) memset(d + W, d[W - 1], cw - W);
            else if (!p) for (int c = W; c < cw; c++) ((mfxU16 *)d)[c] = ((mfxU16 *)d)[W - 1];
            else for (int c = W / 2; c < cw / 2; c++) memcpy(d + (size_t)2 * b * c, d + (size_t)2 * b * (W / 2 - 1), 2 * b);
        }
    }
}

int main(int argc, char **argv) {
    static int rank[MAXF], qp[MAXF], pic[MAXF];
    static double qf[MAXF];
    static char type[MAXF], seen[MAXF];
    static mfxEncodeCtrl ctl[MAXF];
    static mfxExtMBQP mbq[MAXF];
    static mfxExtBuffer *mbx[MAXF];
    int n = 0, trellis = 0, aqclamp = 6, tu = 0, fine = 0, nmb = 0, hevc = 0, bf = 0, reorder = 0, col[4] = {2, 2, 2, -1}, fn = 25, fd = 1, an = 1, ad = 1, naus = 0;
    double aq = 0;
    const char *dev = "/dev/dri/renderD128";
    const char *srcf = NULL;
    if (argc < 3) die("usage: qsvenc <list> <out> src=<raw> w=N h=N depth=8|10 codec=avc|hevc dev=<render node> bf=N reorder=N [fps=N:D sar=N:D prim= trc= matrix= range=]", 0);
    for (int i = 3; i < argc; i++) {
        char *v = strchr(argv[i], '=');
        if (!v) die("arguments are key=value", 0);
        *v++ = 0;
        if (!strcmp(argv[i], "src")) srcf = v;
        else if (!strcmp(argv[i], "w")) W = atoi(v);
        else if (!strcmp(argv[i], "h")) H = atoi(v);
        else if (!strcmp(argv[i], "depth")) depth = atoi(v);
        else if (!strcmp(argv[i], "fps")) sscanf(v, "%d:%d", &fn, &fd);
        else if (!strcmp(argv[i], "sar")) sscanf(v, "%d:%d", &an, &ad);
        else if (!strcmp(argv[i], "codec")) hevc = !strcmp(v, "hevc");
        else if (!strcmp(argv[i], "dev")) dev = v;
        else if (!strcmp(argv[i], "bf")) bf = atoi(v);
        else if (!strcmp(argv[i], "reorder")) reorder = atoi(v);
        else if (!strcmp(argv[i], "trellis")) trellis = atoi(v) != 0;
        else if (!strcmp(argv[i], "aq")) aq = atof(v);
        else if (!strcmp(argv[i], "aqclamp")) aqclamp = atoi(v);
        else if (!strcmp(argv[i], "tu")) tu = atoi(v);
        else if (!strcmp(argv[i], "fine")) fine = atoi(v) != 0;
        else if (!strcmp(argv[i], "prim")) col[0] = atoi(v);
        else if (!strcmp(argv[i], "trc")) col[1] = atoi(v);
        else if (!strcmp(argv[i], "matrix")) col[2] = atoi(v);
        else if (!strcmp(argv[i], "range")) col[3] = atoi(v);
        else die("unknown argument", 0);
    }
    FILE *fl = fopen(argv[1], "r");
    if (!fl) die("cannot open the frame list", 0);
    while (n < MAXF && fscanf(fl, "%d %c %lf %d", &rank[n], &type[n], &qf[n], &pic[n]) == 4) {
        qp[n] = (int)lround(qf[n]);
        if (rank[n] < 0 || rank[n] >= MAXF || pic[n] < -1 || !strchr("IiPBb", type[n])) die("bad frame list line", 0);
        n++;
    }
    fclose(fl);
    if (!n || type[0] != 'I') die("the frame list must open with an I", 0);
    for (int j = 0; j < n; j++) {  /* a permutation of 0..n-1: every picture read is coded once */
        if (rank[j] >= n || seen[rank[j]]++) die("the frame list's ranks are not 0..n-1 once each", 0);
    }

    if (!srcf || W < 16 || H < 16 || W % 2 || H % 2 || (depth != 8 && depth != 10) || (depth == 10 && !hevc)) die("unsupported picture", 0);
    size_t fsz = (size_t)W * H * 3 / 2 * (depth > 8 ? 2 : 1);
    struct stat sb;
    int fdr = open(srcf, O_RDONLY);
    if (fdr < 0 || fstat(fdr, &sb) || sb.st_size < (off_t)fsz) die("cannot read the source pictures", 0);
    const unsigned char *raw = mmap(NULL, sb.st_size, PROT_READ, MAP_PRIVATE, fdr, 0);
    if (raw == MAP_FAILED) die("cannot map the source pictures", 0);
    for (int j = 0; j < n; j++)
        if ((size_t)(pic[j] + 1) * fsz > (size_t)sb.st_size) die("the frame list names a picture past the source's end", 0);

    mfxLoader ld = MFXLoad();
    mfxConfig cfg = ld ? MFXCreateConfig(ld) : NULL;
    mfxSession ses;
    mfxVariant hw = {.Type = MFX_VARIANT_TYPE_U32, .Data.U32 = MFX_IMPL_TYPE_HARDWARE};
    if (!cfg) die("MFXLoad", 0);
    need("impl filter", MFXSetConfigFilterProperty(cfg, (const mfxU8 *)"mfxImplDescription.Impl", hw));
    need("MFXCreateSession", MFXCreateSession(ld, 0, &ses));
    int fdv = open(dev, O_RDWR), maj, min;
    VADisplay dpy = fdv < 0 ? NULL : vaGetDisplayDRM(fdv);
    if (!dpy || vaInitialize(dpy, &maj, &min) != VA_STATUS_SUCCESS) die("cannot open the render node with VA-API", 0);
    need("SetHandle", MFXVideoCORE_SetHandle(ses, MFX_HANDLE_VA_DISPLAY, dpy));

    /* the runtime's SPS reorder depth must reach ours (see the top): without a pyramid it writes 1, with one the
     * bit length of GopRefDist - 1 (HEVC) or its ceil(log2) (AVC); GopRefDist 2^(reorder-1) + 2 gives reorder in both */
    int dist = bf + 1, pyr = reorder >= 2;
    if (pyr && dist < (1 << (reorder - 1)) + 2) dist = (1 << (reorder - 1)) + 2;
    if (reorder && dist < 2) dist = 2;
    mfxExtCodingOption co = {.Header = {MFX_EXTBUFF_CODING_OPTION, sizeof co}, .PicTimingSEI = MFX_CODINGOPTION_OFF,
                             .AUDelimiter = MFX_CODINGOPTION_OFF, .VuiNalHrdParameters = MFX_CODINGOPTION_OFF};
    mfxExtCodingOption2 co2 = {.Header = {MFX_EXTBUFF_CODING_OPTION2, sizeof co2}, .BRefType = pyr ? MFX_B_REF_PYRAMID : MFX_B_REF_OFF};
    if (trellis && !hevc) co2.Trellis = MFX_TRELLIS_I | MFX_TRELLIS_P | MFX_TRELLIS_B;
    mfxExtCodingOption3 co3 = {.Header = {MFX_EXTBUFF_CODING_OPTION3, sizeof co3}, .EnableQPOffset = MFX_CODINGOPTION_OFF};  /* our QP, not the pyramid's */
    if ((aq > 0 || fine) && !hevc) co3.EnableMBQP = MFX_CODINGOPTION_ON;
    mfxExtVideoSignalInfo vsi = {.Header = {MFX_EXTBUFF_VIDEO_SIGNAL_INFO, sizeof vsi}, .VideoFormat = 5, .VideoFullRange = col[3] > 0,
                                 .ColourDescriptionPresent = 1, .ColourPrimaries = col[0], .TransferCharacteristics = col[1], .MatrixCoefficients = col[2]};
    mfxExtBuffer *ext[4] = {&co.Header, &co2.Header, &co3.Header, &vsi.Header};
    mfxVideoParam par = {.AsyncDepth = 1, .IOPattern = MFX_IOPATTERN_IN_SYSTEM_MEMORY, .ExtParam = ext,
                         .NumExtParam = col[0] != 2 || col[1] != 2 || col[2] != 2 || col[3] >= 0 ? 4 : 3};
    par.mfx.CodecId = hevc ? MFX_CODEC_HEVC : MFX_CODEC_AVC;
    par.mfx.CodecProfile = hevc ? (depth == 10 ? MFX_PROFILE_HEVC_MAIN10 : MFX_PROFILE_HEVC_MAIN) : MFX_PROFILE_AVC_HIGH;
    par.mfx.TargetUsage = tu >= 1 && tu <= 7 ? tu : MFX_TARGETUSAGE_BALANCED;
    par.mfx.RateControlMethod = MFX_RATECONTROL_CQP;
    par.mfx.QPI = par.mfx.QPP = par.mfx.QPB = 26 + (depth - 8) * 6;
    par.mfx.GopPicSize = 0xffff;  /* never an I of its own: the types are ours */
    par.mfx.GopRefDist = dist;
    par.mfx.IdrInterval = hevc;   /* HEVC: every I an IDR */
    par.mfx.NumRefFrame = dist > 1 ? 3 : 1;  /* the runtime raises it for a deeper pyramid */
    par.mfx.EncodedOrder = 1;
    par.mfx.FrameInfo = (mfxFrameInfo){
        .FourCC = depth == 10 ? MFX_FOURCC_P010 : MFX_FOURCC_NV12, .ChromaFormat = MFX_CHROMAFORMAT_YUV420,
        .BitDepthLuma = depth, .BitDepthChroma = depth, .Shift = depth == 10, .PicStruct = MFX_PICSTRUCT_PROGRESSIVE,
        .Width = (W + 15) & ~15, .Height = (H + 15) & ~15, .CropW = W, .CropH = H,
        .FrameRateExtN = fn > 0 ? fn : 25, .FrameRateExtD = fd > 0 ? fd : 1, .AspectRatioW = an > 0 ? an : 1, .AspectRatioH = ad > 0 ? ad : 1};
    /* Arrow Lake codes AVC on the low-power (VDEnc) path only, older parts B frames on the other only: the
     * runtime's own choice first, then each by name */
    static const mfxU16 lows[] = {MFX_CODINGOPTION_UNKNOWN, MFX_CODINGOPTION_ON, MFX_CODINGOPTION_OFF};
    mfxStatus st = MFX_ERR_UNSUPPORTED;
    for (int i = 0; i < 3; i++) {
        mfxVideoParam p = par;
        p.mfx.LowPower = lows[i];
        st = MFXVideoENCODE_Init(ses, &p);
        if (st >= 0 && st != MFX_WRN_PARTIAL_ACCELERATION) break;  /* partial: a CPU encode, which is not ours to run */
        if (st >= 0) { MFXVideoENCODE_Close(ses); st = MFX_ERR_UNSUPPORTED; }
    }
    need("Init", st);
    /* GetVideoParam fills only the ext buffers attached to it: the readback shows whether the runtime kept the options */
    mfxExtCodingOption2 gco2 = {.Header = {MFX_EXTBUFF_CODING_OPTION2, sizeof gco2}};
    mfxExtCodingOption3 gco3 = {.Header = {MFX_EXTBUFF_CODING_OPTION3, sizeof gco3}};
    mfxExtBuffer *gext[2] = {&gco2.Header, &gco3.Header};
    mfxVideoParam got = {.ExtParam = gext, .NumExtParam = trellis || aq > 0 || fine ? 2 : 0};
    need("GetVideoParam", MFXVideoENCODE_GetVideoParam(ses, &got));
    fprintf(stderr, "qsvenc: low power %s, GopRefDist %d, NumRefFrame %d, pyramid %d",
            got.mfx.LowPower == MFX_CODINGOPTION_ON ? "on" : "off", got.mfx.GopRefDist, got.mfx.NumRefFrame, pyr);
    if (trellis) fprintf(stderr, ", trellis %d", (int)gco2.Trellis);
    if (tu) fprintf(stderr, ", tu %d", (int)got.mfx.TargetUsage);
    fputc('\n', stderr);
    if ((aq > 0 || fine) && !hevc) {
        if (gco3.EnableMBQP == MFX_CODINGOPTION_ON) nmb = ((W + 15) / 16) * ((H + 15) / 16);
        else fprintf(stderr, "qsvenc: mbqp off\n");  /* kept off: encode as without aq or fine */
    }
    mfxBitstream bs = {0};
    bs.MaxLength = (mfxU32)got.mfx.BufferSizeInKB * 1000 * (got.mfx.BRCParamMultiplier ? got.mfx.BRCParamMultiplier : 1);
    if (bs.MaxLength < fsz) bs.MaxLength = fsz;  /* no picture codes to more than its raw size plus headers */
    if (!(bs.Data = malloc(bs.MaxLength += 65536))) die("alloc", 0);
    FILE *fo = fopen(argv[2], "wb");
    if (!fo) die("cannot open the output", 0);

    for (int j = 0; j <= n; j++) {  /* j == n: drain */
        mfxFrameSurface1 *s = NULL;
        if (j < n) {
            need("GetSurfaceForEncode", MFXMemory_GetSurfaceForEncode(ses, &s));
            need("Map", s->FrameInterface->Map(s, MFX_MAP_WRITE));
            fill(s, pic[j] < 0 ? NULL : raw + (size_t)pic[j] * fsz);
            need("Unmap", s->FrameInterface->Unmap(s));
            int fm = fine && qf[j] - floor(qf[j]) > 0.01 && qf[j] >= 10 && qf[j] < 51;  /* fine wins over aq on a fractional frame */
            if (nmb && pic[j] >= 0 && (fm || (aq > 0 && qp[j] <= 51 - aqclamp))) {  /* no map on a flat grey picture, nor above 51 - clamp: QP 51 skip frames have no room to raise */
                mfxU8 *m = malloc(nmb);
                if (!m) die("alloc", 0);
                if (fm) qsvfine_map(nmb, qf[j], m);
                else qsvaq_map(raw + (size_t)pic[j] * fsz, W, H, aq, qp[j] < 1 ? 1 : qp[j] > 51 ? 51 : qp[j], aqclamp, m);
                mbq[j] = (mfxExtMBQP){.Header = {MFX_EXTBUFF_MBQP, sizeof mbq[j]}, .Mode = MFX_MBQP_MODE_QP_VALUE, .BlockSize = 16,
                                      .NumQPAlloc = nmb, .QP = m};
                mbx[j] = &mbq[j].Header;
                ctl[j].ExtParam = &mbx[j];
                ctl[j].NumExtParam = 1;
            }
            s->Data.FrameOrder = rank[j];
            ctl[j].FrameType = type[j] == 'I' ? MFX_FRAMETYPE_I | MFX_FRAMETYPE_IDR | MFX_FRAMETYPE_REF
                             : type[j] == 'i' ? MFX_FRAMETYPE_I | MFX_FRAMETYPE_REF
                             : type[j] == 'P' ? MFX_FRAMETYPE_P | MFX_FRAMETYPE_REF
                             : type[j] == 'B' ? MFX_FRAMETYPE_B | MFX_FRAMETYPE_REF : MFX_FRAMETYPE_B;
            ctl[j].QP = (qp[j] < 1 ? 1 : qp[j] > 51 ? 51 : qp[j]) + (depth - 8) * 6;  /* 0 would mean "the stream's QP" */
        }
        for (;;) {
            mfxSyncPoint sp = NULL;
            do {
                st = MFXVideoENCODE_EncodeFrameAsync(ses, s ? &ctl[j] : NULL, s, &bs, &sp);
                if (st == MFX_WRN_DEVICE_BUSY) usleep(1000);
            } while (st == MFX_WRN_DEVICE_BUSY);
            if (st != MFX_ERR_MORE_DATA) need("EncodeFrameAsync", st);
            if (sp) {
                do st = MFXVideoCORE_SyncOperation(ses, sp, 60000); while (st == MFX_WRN_IN_EXECUTION);
                need("SyncOperation", st);
                if (fwrite(bs.Data + bs.DataOffset, 1, bs.DataLength, fo) != bs.DataLength) die("write", 0);
                bs.DataOffset = bs.DataLength = 0;
                naus++;
            }
            if (s || !sp) break;  /* draining: until the encoder has no more */
        }
        if (s) s->FrameInterface->Release(s);  /* the encoder holds its own reference */
    }
    if (fclose(fo)) die("write", 0);
    MFXVideoENCODE_Close(ses);
    MFXClose(ses);
    MFXUnload(ld);
    munmap((void *)raw, sb.st_size);
    vaTerminate(dpy);
    close(fdv);
    fprintf(stderr, "qsvenc: %d pictures in, %d access units out\n", n, naus);
    return naus == n ? 0 : 1;
}
