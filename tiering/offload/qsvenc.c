/* qsvenc: one IDR GOP on Intel Quick Sync (oneVPL, VA-API) with every picture's type and QP forced.
 *
 *   qsvenc <list> <out> codec=avc|hevc dev=/dev/dri/renderD128 bf=N reorder=N
 *          [prim=N trc=N matrix=N range=0|1] < in.y4m
 *
 * stdin: y4m in DISPLAY order, C420 (8-bit) or C420p10 (HEVC Main 10).
 * list:  the pictures in DECODE order, one line each: <display rank> <I|i|P|B|b> <QP>
 *        I an IDR, i an I that is not (a sync sample inside the GOP: pictures after it may refer to ones before it),
 *        P, B a B other pictures refer to, b a B nothing refers to. QP is the slice QP (the x264/x265 qpfile scale): for 10-bit the API counts from -12, so 12 is added here.
 * out:   the Annex-B stream, one access unit per picture, in the list's order.
 *
 * The encoder runs in EncodedOrder: it reorders nothing and takes each picture's type from us, so any decode
 * order the list gives comes out. Only pictures read but not yet due are held (the reorder depth), never the GOP.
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
#include <string.h>
#include <unistd.h>
#include <va/va.h>
#include <va/va_drm.h>
#include <vpl/mfx.h>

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
static unsigned char *raw;  /* one y4m picture */

/* raw (planar 4:2:0, 16-bit little endian above 8 bits) into a mapped NV12 or P010 surface, edges repeated out to
 * the coded size */
static void fill(mfxFrameSurface1 *s) {
    int cw = s->Info.Width, ch = s->Info.Height, pitch = (s->Data.PitchHigh << 16) | s->Data.PitchLow, hw = W / 2, hh = H / 2;
    const unsigned char *y = raw, *u = raw + (size_t)W * H * (depth > 8 ? 2 : 1), *v = u + (size_t)hw * hh * (depth > 8 ? 2 : 1);
    for (int r = 0; r < ch; r++) {
        int sr = r < H ? r : H - 1;
        if (depth == 8) {
            unsigned char *d = s->Data.Y + (size_t)r * pitch;
            memcpy(d, y + (size_t)sr * W, W);
            memset(d + W, d[W - 1], cw - W);
        } else {
            mfxU16 *d = (mfxU16 *)(s->Data.Y + (size_t)r * pitch);
            const unsigned char *p = y + (size_t)sr * W * 2;
            for (int c = 0; c < cw; c++) { int sc = c < W ? c : W - 1; d[c] = (p[2 * sc] | p[2 * sc + 1] << 8) << 6; }
        }
    }
    for (int r = 0; r < ch / 2; r++) {
        int sr = r < hh ? r : hh - 1;
        for (int c = 0; c < cw / 2; c++) {
            int sc = c < hw ? c : hw - 1;
            if (depth == 8) {
                unsigned char *d = s->Data.UV + (size_t)r * pitch + 2 * c;
                d[0] = u[(size_t)sr * hw + sc]; d[1] = v[(size_t)sr * hw + sc];
            } else {
                mfxU16 *d = (mfxU16 *)(s->Data.UV + (size_t)r * pitch) + 2 * c;
                const unsigned char *pu = u + ((size_t)sr * hw + sc) * 2, *pv = v + ((size_t)sr * hw + sc) * 2;
                d[0] = (pu[0] | pu[1] << 8) << 6; d[1] = (pv[0] | pv[1] << 8) << 6;
            }
        }
    }
}

int main(int argc, char **argv) {
    static int rank[MAXF], qp[MAXF];
    static char type[MAXF];
    static mfxFrameSurface1 *held[MAXF];
    static mfxEncodeCtrl ctl[MAXF];
    int n = 0, hevc = 0, bf = 0, reorder = 0, col[4] = {2, 2, 2, -1}, fn = 25, fd = 1, an = 1, ad = 1, nread = 0, naus = 0;
    const char *dev = "/dev/dri/renderD128";
    char hdr[256], *t;
    if (argc < 3) die("usage: qsvenc <list> <out> codec=avc|hevc dev=<render node> bf=N reorder=N [prim= trc= matrix= range=] < in.y4m", 0);
    for (int i = 3; i < argc; i++) {
        char *v = strchr(argv[i], '=');
        if (!v) die("arguments are key=value", 0);
        *v++ = 0;
        if (!strcmp(argv[i], "codec")) hevc = !strcmp(v, "hevc");
        else if (!strcmp(argv[i], "dev")) dev = v;
        else if (!strcmp(argv[i], "bf")) bf = atoi(v);
        else if (!strcmp(argv[i], "reorder")) reorder = atoi(v);
        else if (!strcmp(argv[i], "prim")) col[0] = atoi(v);
        else if (!strcmp(argv[i], "trc")) col[1] = atoi(v);
        else if (!strcmp(argv[i], "matrix")) col[2] = atoi(v);
        else if (!strcmp(argv[i], "range")) col[3] = atoi(v);
        else die("unknown argument", 0);
    }
    FILE *fl = fopen(argv[1], "r");
    if (!fl) die("cannot open the frame list", 0);
    while (n < MAXF && fscanf(fl, "%d %c %d", &rank[n], &type[n], &qp[n]) == 3) {
        if (rank[n] < 0 || rank[n] >= MAXF || !strchr("IiPBb", type[n])) die("bad frame list line", 0);
        n++;
    }
    fclose(fl);
    if (!n || type[0] != 'I') die("the frame list must open with an I", 0);
    for (int j = 0; j < n; j++) {  /* a permutation of 0..n-1: every picture read is coded once */
        if (rank[j] >= n || held[rank[j]]) die("the frame list's ranks are not 0..n-1 once each", 0);
        held[rank[j]] = (void *)1;
    }
    memset(held, 0, sizeof held);

    if (!fgets(hdr, sizeof hdr, stdin) || strncmp(hdr, "YUV4MPEG2", 9)) die("stdin is not y4m", 0);
    for (t = strtok(hdr, " \n"); t; t = strtok(NULL, " \n")) {
        if (*t == 'W') W = atoi(t + 1);
        else if (*t == 'H') H = atoi(t + 1);
        else if (*t == 'F') sscanf(t + 1, "%d:%d", &fn, &fd);
        else if (*t == 'A') sscanf(t + 1, "%d:%d", &an, &ad);
        else if (*t == 'C') { if (strncmp(t + 1, "420", 3)) die("y4m is not 4:2:0", 0); if (strstr(t, "p10")) depth = 10; else if (strstr(t, "p1")) die("y4m bit depth", 0); }
    }
    if (W < 16 || H < 16 || W % 2 || H % 2 || (depth == 10 && !hevc)) die("unsupported picture", 0);
    size_t fsz = (size_t)W * H * 3 / 2 * (depth > 8 ? 2 : 1);
    if (!(raw = malloc(fsz))) die("alloc", 0);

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
    mfxExtCodingOption3 co3 = {.Header = {MFX_EXTBUFF_CODING_OPTION3, sizeof co3}, .EnableQPOffset = MFX_CODINGOPTION_OFF};  /* our QP, not the pyramid's */
    mfxExtVideoSignalInfo vsi = {.Header = {MFX_EXTBUFF_VIDEO_SIGNAL_INFO, sizeof vsi}, .VideoFormat = 5, .VideoFullRange = col[3] > 0,
                                 .ColourDescriptionPresent = 1, .ColourPrimaries = col[0], .TransferCharacteristics = col[1], .MatrixCoefficients = col[2]};
    mfxExtBuffer *ext[4] = {&co.Header, &co2.Header, &co3.Header, &vsi.Header};
    mfxVideoParam par = {.AsyncDepth = 1, .IOPattern = MFX_IOPATTERN_IN_SYSTEM_MEMORY, .ExtParam = ext,
                         .NumExtParam = col[0] != 2 || col[1] != 2 || col[2] != 2 || col[3] >= 0 ? 4 : 3};
    par.mfx.CodecId = hevc ? MFX_CODEC_HEVC : MFX_CODEC_AVC;
    par.mfx.CodecProfile = hevc ? (depth == 10 ? MFX_PROFILE_HEVC_MAIN10 : MFX_PROFILE_HEVC_MAIN) : MFX_PROFILE_AVC_HIGH;
    par.mfx.TargetUsage = MFX_TARGETUSAGE_BALANCED;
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
    mfxVideoParam got = {0};
    need("GetVideoParam", MFXVideoENCODE_GetVideoParam(ses, &got));
    fprintf(stderr, "qsvenc: low power %s, GopRefDist %d, NumRefFrame %d, pyramid %d\n",
            got.mfx.LowPower == MFX_CODINGOPTION_ON ? "on" : "off", got.mfx.GopRefDist, got.mfx.NumRefFrame, pyr);
    mfxBitstream bs = {0};
    bs.MaxLength = (mfxU32)got.mfx.BufferSizeInKB * 1000 * (got.mfx.BRCParamMultiplier ? got.mfx.BRCParamMultiplier : 1);
    if (bs.MaxLength < fsz) bs.MaxLength = fsz;  /* no picture codes to more than its raw size plus headers */
    if (!(bs.Data = malloc(bs.MaxLength += 65536))) die("alloc", 0);
    FILE *fo = fopen(argv[2], "wb");
    if (!fo) die("cannot open the output", 0);

    for (int j = 0; j <= n; j++) {  /* j == n: drain */
        mfxFrameSurface1 *s = NULL;
        if (j < n) {
            while (nread <= rank[j]) {  /* read up to the picture now due; the ones before it wait in held */
                if (!fgets(hdr, sizeof hdr, stdin) || strncmp(hdr, "FRAME", 5) || fread(raw, 1, fsz, stdin) != fsz) die("y4m ends early", 0);
                need("GetSurfaceForEncode", MFXMemory_GetSurfaceForEncode(ses, &s));
                need("Map", s->FrameInterface->Map(s, MFX_MAP_WRITE));
                fill(s);
                need("Unmap", s->FrameInterface->Unmap(s));
                held[nread++] = s;
            }
            s = held[rank[j]];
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
        if (s) { held[rank[j]] = NULL; s->FrameInterface->Release(s); }  /* the encoder holds its own reference */
    }
    if (fclose(fo)) die("write", 0);
    MFXVideoENCODE_Close(ses);
    MFXClose(ses);
    MFXUnload(ld);
    vaTerminate(dpy);
    close(fdv);
    fprintf(stderr, "qsvenc: %d pictures in, %d access units out\n", n, naus);
    return naus == n ? 0 : 1;
}
