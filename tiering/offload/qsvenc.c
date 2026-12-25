/* qsvenc: one IDR GOP on Intel Quick Sync (oneVPL, VA-API) with every picture's type and QP forced.
 *
 *   qsvenc <list> <out> src=<raw> w=N h=N depth=8|10 codec=avc|hevc dev=/dev/dri/renderD128 bf=N reorder=N
 *          [fps=N:D sar=N:D prim=N trc=N matrix=N range=0|1 trellis=0|1 tu=1..7]
 *          [extbrc=1 fill=F recodes=N nal=<Annex-B file> npic=N]   (src= is then not needed when nal= is given)
 *
 * src:   decoded pictures, NV12 (8-bit) or P010 (HEVC Main 10) back to back, w x h each, as ffmpeg's rawvideo writes
 *        them: no conversion on the way in, and any picture can be read by any number of passes.
 * list:  the pictures in DECODE order, one line each: <display rank> <I|i|P|B|b> <QP> <src picture, -1 flat grey>
 *        I an IDR, i an I that is not (a sync sample inside the GOP: pictures after it may refer to ones before it),
 *        P, B a B other pictures refer to, b a B nothing refers to. QP is the slice QP (the x264/x265
 *        qpfile scale): for 10-bit the API counts from -12, so 12 is added here. The src picture is the one that
 *        rank shows: frozen and repeated pictures name the same one, so no caller touches a pixel.
 * out:   the Annex-B stream, one access unit per picture, in the list's order.
 * trellis: AVC only: trellis quantisation on every frame type; the runtime's answer is printed (it may keep it off).
 * tu:    TargetUsage 1 (best quality) to 7; unset: 4 (balanced), as always.
 *
 * extbrc=1: one pass fits every frame to its byte budget. The list gets a 5th column, the frame's budget in the encoder's
 *        CodedFrameSize terms, and the 3rd column becomes the START QP. The encoder runs VBR with the external BRC
 *        callbacks (the runtime then drives the hardware at plain CQP with the QpY we return, so nothing else moves the
 *        QP) and recodes a frame inside the pass: over budget -> BIG_FRAME with a higher QP, taken from the frame's own
 *        QP -> size attempts (deterministic: the same QP gives the same size); after a BIG, a size under fill= of the
 *        budget (default 0.85) -> one SMALL_FRAME with a lower QP, while the runtime still honours it. recodes= caps
 *        them per frame (default 6). The runtime ships the LAST attempt, so a probe never ends on an unknown QP: a
 *        lower QP is only tried between the highest QP known over and this one, and an over attempt after a fit is
 *        known goes back to that fit. At QP 51 a frame is accepted over (a BIG there becomes a panic skip). A frame
 *        left over budget does not fail the run: the sidecar says so and the caller falls back for it. AVC and HEVC (8-bit and Main 10).
 *        QPs are the slice QP in both depths (1..51): 10-bit CQP offsets its QP by +12 for the API, but the ExtBRC callback's
 *        QpY is the slice QP itself (measured from the slice headers: QpY 30 codes slice QP 30). Start QP: a start far below the
 *        fit (4K HEVC, first attempt 5x over its budget or more) has made the runtime fail a SMALL recode with
 *        MFX_ERR_DEVICE_FAILED (exit 1, nothing usable): start near the fit, or fall back on a non-zero exit.
 * <out>.fr (extbrc=1): a line per frame in list order: <index> <CodedFrameSize> <QP> <recodes> <over 0|1>, the attempt
 *        the bitstream holds.
 * nal=:  the source is an Annex-B AVC or HEVC stream the encoder's own session decodes into video memory (no spool, no copy);
 *        list src n is the n-th decoded picture in display order (what ffmpeg's rawvideo spool numbers), -1 flat grey.
 * exit codes: 0 done; 1 any failure (one line on stderr); 3 "nal= too many surfaces": the decoded pictures would pass 1 GiB
 *        (W*H*3/2 per picture, counted from npic= or the list, then from the decoder) - nothing is encoded, the
 *        caller falls back to the src= spool path.
 * npic=N (with nal=): exit 1 unless the stream decodes to exactly N pictures.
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
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/stat.h>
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
/* one more 1 ms wait on MFX_WRN_DEVICE_BUSY; n counts the waits of one call, a device busy for 2 s is stuck */
static void busy_wait(int *n, const char *what) {
    if (++*n > 2000) die(what, MFX_WRN_DEVICE_BUSY);
    usleep(1000);
}

static int W, H, depth = 8;

/* ---- extbrc: per-frame fitting inside one encode pass ---- */
enum { BR_OK, BR_BIG, BR_SMALL };
#define NATT 16
typedef struct { int budget, qp, na, aq[NATT], as[NATT], nrec, big, small, over, size, fqp; } Fr;
static Fr *fr;
static int fr_n, fr_cap = 6, fr_glitch;
static double fr_fill = 0.85;

/* the step in ln(size) per QP from the two attempts nearest to qp (different QPs), else AVC's 2^(1/6) */
static double slope(const Fr *f) {
    int a = -1, b = -1;
    for (int i = 0; i < f->na; i++) {
        if (f->aq[i] == f->qp) a = i;
    }
    for (int i = 0; a >= 0 && i < f->na; i++)
        if (f->aq[i] != f->qp && (b < 0 || abs(f->aq[i] - f->qp) < abs(f->aq[b] - f->qp))) b = i;
    double d = 0.1155;
    if (a >= 0 && b >= 0 && f->as[a] > 0 && f->as[b] > 0) d = (log(f->as[b]) - log(f->as[a])) / (f->aq[a] - f->aq[b]);
    return d < 0.04 ? 0.04 : d > 0.3 ? 0.3 : d;
}

/* one finished attempt of frame f at f->qp: BR_OK, or BR_BIG / BR_SMALL with the next QP in *nq. f->size, fqp and over
 * always describe this attempt: if the runtime does not recode after a BIG or SMALL, it is the one it ships */
static int brc_decide(Fr *f, int size, int nrec, int *nq) {
    int fit = 99, maxover = 0;
    if (f->na < NATT) { f->aq[f->na] = f->qp; f->as[f->na++] = size; }
    f->size = size; f->fqp = f->qp; f->nrec = nrec;
    for (int i = 0; i < f->na; i++) {
        if (f->as[i] > f->budget) { if (f->aq[i] > maxover) maxover = f->aq[i]; }
        else if (f->aq[i] < fit) fit = f->aq[i];
    }
    f->over = size > f->budget;
    if (f->over) {
        if (f->qp >= 51 || f->na >= NATT || (nrec >= fr_cap && fit == 99)) return BR_OK;  /* never a BIG at 51: the runtime skips the frame */
        int left = fr_cap - nrec, d = (int)ceil(log((double)size / (f->budget * 0.97)) / slope(f));
        if (left <= 1 && fit == 99) d += 2;  /* the last try: lean to fitting */
        *nq = f->qp + (d < 1 ? 1 : d);
        if (fit != 99 && (fit <= f->qp || *nq > fit || left <= 1)) *nq = fit;  /* a known fit, never an unknown QP at the end */
        if (*nq > 51) *nq = 51;
        f->big = 1;
        return BR_BIG;
    }
    if (f->big && !f->small && nrec <= 2 && nrec < fr_cap && size < fr_fill * f->budget && f->qp > 1) {  /* SMALL: the runtime recodes it while m_repack <= 2 */
        int d = (int)floor(log(f->budget * 0.97 / size) / slope(f));
        *nq = f->qp - (d < 1 ? 1 : d);
        if (*nq <= maxover) *nq = maxover + 1;  /* at or below a QP known over is a wasted, risky probe */
        if (*nq < f->qp) { f->small = 1; return BR_SMALL; }
    }
    return BR_OK;
}
static mfxStatus nop_init(mfxHDL p, mfxVideoParam *par) { (void)p; (void)par; return MFX_ERR_NONE; }
static mfxStatus nop_close(mfxHDL p) { (void)p; return MFX_ERR_NONE; }
static mfxStatus brc_ctrl(mfxHDL p, mfxBRCFrameParam *par, mfxBRCFrameCtrl *ctrl) {
    (void)p;
    memset(ctrl, 0, sizeof *ctrl);
    if (par->EncodedOrder >= (mfxU32)fr_n) { fr_glitch = 1; return MFX_ERR_NONE; }  /* EncodedOrder is the list index: one GOP a process */
    ctrl->QpY = fr[par->EncodedOrder].qp;  /* the slice QP itself, 10-bit too (ctl.QP of the CQP path is offset by +12; measured: QpY 30 gives slice QP 30) */
    return MFX_ERR_NONE;
}
static mfxStatus brc_update(mfxHDL p, mfxBRCFrameParam *par, mfxBRCFrameCtrl *ctrl, mfxBRCFrameStatus *st) {
    int nq = 0;
    (void)p; (void)ctrl;
    memset(st, 0, sizeof *st);
    if (par->EncodedOrder >= (mfxU32)fr_n) { fr_glitch = 1; return MFX_ERR_NONE; }
    Fr *f = &fr[par->EncodedOrder];
    int r = brc_decide(f, (int)par->CodedFrameSize, par->NumRecode, &nq);
    st->BRCStatus = r == BR_BIG ? MFX_BRC_BIG_FRAME : r == BR_SMALL ? MFX_BRC_SMALL_FRAME : MFX_BRC_OK;
    if (getenv("QSVENC_DEBUG")) fprintf(stderr, "frame %d rec %d: qp %d size %d budget %d -> %s%s%d\n", (int)par->EncodedOrder, par->NumRecode, f->qp, (int)par->CodedFrameSize, f->budget, r == BR_BIG ? "BIG" : r == BR_SMALL ? "SMALL" : "OK", r ? " qp " : "", r ? nq : 0);
    if (r != BR_OK) f->qp = nq;
    return MFX_ERR_NONE;
}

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

/* GopRefDist for the longest B run and the deepest reorder. The runtime's SPS reorder depth must reach ours (see the top):
 * without a pyramid it writes 1, with one the bit length of GopRefDist - 1 (HEVC) or its ceil(log2) (AVC); GopRefDist
 * 2^(reorder-1) + 2 gives reorder in both */
static int ref_dist(int bf, int reorder, int hevc) {
    int dist = bf + 1, pyr = reorder >= 2;
    if (pyr && dist < (1 << (reorder - 1)) + 2) dist = (1 << (reorder - 1)) + 2;
    if (reorder && dist < 2) dist = 2;
    if (pyr && !hevc && dist > 8) dist = 8; /* AVC above 8: the runtime drops the pyramid and writes 1. Our types and order
                                             * carry a longer run; HEVC writes 3 there, and fails on a run past its distance */
    return dist;
}

#ifndef QSVENC_NO_MAIN  /* the unit test includes this file for the fitting logic above */
#define DEC_POOL 16  /* the decoder's own DPB and reorder surfaces (HEVC up to 16), on top of the pictures the list holds */
#define NAL_CAP ((size_t)1 << 30)  /* decoded pictures held at once (from their first to their last use in the list): past 1 GiB exit 3, the caller uses src= */
static void too_many(size_t frames) {
    fprintf(stderr, "qsvenc: nal= too many surfaces: %zu pictures held at once of %zu bytes exceed %zu MiB\n", frames, (size_t)W * H * 3 / 2 * (depth > 8 ? 2 : 1), NAL_CAP >> 20);
    exit(3);
}
/* the Annex-B stream at path, decoded into video memory a picture at a time (decode_next), display order as the decoder emits
 * it. The encoder reads a held picture in place, any number of times; main releases it after its last use in the list. */
static struct { unsigned char *data; mfxBitstream ib; int drain, nbusy; mfxSession ses; } dc;
static void decode_open(mfxSession ses, const char *path, int hevc) {
    FILE *f = fopen(path, "rb");
    if (!f) die("cannot open nal=", 0);
    fseek(f, 0, SEEK_END);
    long len = ftell(f);
    fseek(f, 0, SEEK_SET);
    dc.data = len > 0 ? malloc(len) : NULL;
    if (!dc.data || fread(dc.data, 1, len, f) != (size_t)len) die("cannot read nal=", 0);
    fclose(f);
    dc.ses = ses;
    dc.ib = (mfxBitstream){.Data = dc.data, .DataLength = len, .MaxLength = len};
    mfxVideoParam dp = {.IOPattern = MFX_IOPATTERN_OUT_VIDEO_MEMORY};
    dp.mfx.CodecId = hevc ? MFX_CODEC_HEVC : MFX_CODEC_AVC;
    need("nal= DecodeHeader", MFXVideoDECODE_DecodeHeader(ses, &dc.ib, &dp));
    if (dp.mfx.FrameInfo.CropW != W || dp.mfx.FrameInfo.CropH != H || dp.mfx.FrameInfo.FourCC != (depth > 8 ? MFX_FOURCC_P010 : MFX_FOURCC_NV12) ||
        (dp.mfx.FrameInfo.BitDepthLuma ? dp.mfx.FrameInfo.BitDepthLuma : 8) != depth) die(depth > 8 ? "nal= is not 10-bit P010 at w= x h=" : "nal= is not 8-bit NV12 at w= x h=", 0);
    dp.IOPattern = MFX_IOPATTERN_OUT_VIDEO_MEMORY;
    dp.AsyncDepth = 1;
    need("nal= DecodeInit", MFXVideoDECODE_Init(ses, &dp));
}
/* the next decoded picture, synced; NULL at the end of the stream */
static mfxFrameSurface1 *decode_next(void) {
    for (;;) {
        mfxFrameSurface1 *o = NULL;
        mfxSyncPoint sp = NULL;
        mfxStatus st = MFXVideoDECODE_DecodeFrameAsync(dc.ses, dc.drain ? NULL : &dc.ib, NULL, &o, &sp);
        if (st == MFX_WRN_DEVICE_BUSY) { busy_wait(&dc.nbusy, "nal= decode kept reporting the device busy"); continue; }
        dc.nbusy = 0;
        if (st == MFX_ERR_MORE_DATA) { if (dc.drain) return NULL; dc.drain = 1; continue; }
        if (st == MFX_ERR_MORE_SURFACE || st == MFX_WRN_VIDEO_PARAM_CHANGED) continue;
        need("nal= decode", st);
        if (sp && o) {
            do st = MFXVideoCORE_SyncOperation(dc.ses, sp, 60000); while (st == MFX_WRN_IN_EXECUTION);
            need("nal= decode sync", st);
            return o;
        }
    }
}

int main(int argc, char **argv) {
    static int rank[MAXF], qp[MAXF], pic[MAXF], bud[MAXF], dlen[MAXF];
    static char type[MAXF], seen[MAXF];
    static mfxEncodeCtrl ctl[MAXF];
    int n = 0, hevc = 0, bf = 0, reorder = 0, col[4] = {2, 2, 2, -1}, fn = 25, fd = 1, an = 1, ad = 1, naus = 0, extbrc = 0, trellis = 0, tu = 0, tu_set = 0, npic = -1;
    const char *dev = "/dev/dri/renderD128";
    const char *srcf = NULL, *nalf = NULL;
    static mfxFrameSurface1 *dec[MAXF];  /* the decoded pictures held, by display index (NULL: not decoded yet, or released) */
    static int last[MAXF], head[MAXF], nxt[MAXF];  /* last use of each picture in the list; the pictures whose last use is frame j, chained from head[j] */
    int ndec = 0;
    if (argc < 3) die("usage: qsvenc <list> <out> src=<raw> w=N h=N depth=8|10 codec=avc|hevc dev=<render node> bf=N reorder=N [fps=N:D sar=N:D prim= trc= matrix= range= trellis= tu= extbrc= fill= recodes= nal= npic=]", 0);
    for (int i = 3; i < argc; i++) {
        char *v = strchr(argv[i], '=');
        if (!v) die("arguments are key=value", 0);
        *v++ = 0;
        if (!strcmp(argv[i], "src")) srcf = v;
        else if (!strcmp(argv[i], "nal")) nalf = v;
        else if (!strcmp(argv[i], "npic")) npic = atoi(v);
        else if (!strcmp(argv[i], "extbrc")) extbrc = atoi(v) != 0;
        else if (!strcmp(argv[i], "fill")) fr_fill = atof(v);
        else if (!strcmp(argv[i], "recodes")) fr_cap = atoi(v) < 0 ? 0 : atoi(v) > 12 ? 12 : atoi(v);
        else if (!strcmp(argv[i], "trellis")) trellis = atoi(v) != 0;
        else if (!strcmp(argv[i], "tu")) tu = atoi(v), tu_set = 1;
        else if (!strcmp(argv[i], "w")) W = atoi(v);
        else if (!strcmp(argv[i], "h")) H = atoi(v);
        else if (!strcmp(argv[i], "depth")) depth = atoi(v);
        else if (!strcmp(argv[i], "fps")) sscanf(v, "%d:%d", &fn, &fd);
        else if (!strcmp(argv[i], "sar")) sscanf(v, "%d:%d", &an, &ad);
        else if (!strcmp(argv[i], "codec")) hevc = !strcmp(v, "hevc");
        else if (!strcmp(argv[i], "dev")) dev = v;
        else if (!strcmp(argv[i], "bf")) bf = atoi(v);
        else if (!strcmp(argv[i], "reorder")) reorder = atoi(v);
        else if (!strcmp(argv[i], "prim")) col[0] = atoi(v);
        else if (!strcmp(argv[i], "trc")) col[1] = atoi(v);
        else if (!strcmp(argv[i], "matrix")) col[2] = atoi(v);
        else if (!strcmp(argv[i], "range")) col[3] = atoi(v);
        else die("unknown argument", 0);
    }
    if (trellis && hevc) die("trellis=1 is AVC only (HEVC does not take it yet)", 0);
    if (tu_set && (tu < 1 || tu > 7)) die("tu= must be 1 to 7", 0);
    FILE *fl = fopen(argv[1], "r");
    if (!fl) die("cannot open the frame list", 0);
    char line[256], m[128];
    for (int ln = 1; fgets(line, sizeof line, fl); ln++) {  /* one line a frame: 4 fields, extbrc=1: 5; blank lines skipped */
        int r, q, p, bd = 0, k, want = extbrc ? 5 : 4;
        char t, x[2];
        if (strlen(line) == sizeof line - 1 && line[sizeof line - 2] != '\n') { snprintf(m, sizeof m, "frame list line %d is too long", ln); die(m, 0); }
        k = extbrc ? sscanf(line, "%d %c %d %d %d %1s", &r, &t, &q, &p, &bd, x) : sscanf(line, "%d %c %d %d %1s", &r, &t, &q, &p, x);
        if (k == EOF) continue;
        if (k != want) {
            snprintf(m, sizeof m, "frame list line %d has %s%d fields, expected %d%s", ln, k > want ? "more than " : "", k > want ? want : k, want,
                     extbrc ? " (extbrc=1: the 5th column is the byte budget)" : "");
            die(m, 0);
        }
        if (n >= MAXF) { snprintf(m, sizeof m, "frame list line %d: more than %d frames", ln, MAXF); die(m, 0); }
        if (r < 0 || r >= MAXF || p < -1 || !strchr("IiPBb", t)) { snprintf(m, sizeof m, "bad frame list line %d", ln); die(m, 0); }
        if (extbrc && bd < 1) { snprintf(m, sizeof m, "frame list line %d: byte budget below 1", ln); die(m, 0); }
        rank[n] = r; type[n] = t; qp[n] = q; pic[n] = p; bud[n] = bd;
        n++;
    }
    fclose(fl);
    if (!n || type[0] != 'I') die("the frame list must open with an I", 0);
    for (int j = 0; j < n; j++) {  /* a permutation of 0..n-1: every picture read is coded once */
        if (rank[j] >= n || seen[rank[j]]++) die("the frame list's ranks are not 0..n-1 once each", 0);
    }

    if ((!srcf == !nalf) || W < 16 || H < 16 || W % 2 || H % 2 || (depth != 8 && depth != 10) || (depth == 10 && !hevc)) die("unsupported picture", 0);
    size_t fsz = (size_t)W * H * 3 / 2 * (depth > 8 ? 2 : 1);
    if (nalf) {  /* before the device is touched: the most pictures held at once, each from the frame that makes it decoded to its last use */
        int mx = 0, c = 0, peak = 0, md = 0;
        for (int i = 0; i < MAXF; i++) last[i] = head[i] = -1;
        for (int j = 0; j < n; j++) {
            if (pic[j] >= MAXF || (npic >= 0 && pic[j] >= npic)) die("the frame list names a picture past the nal= stream's end", 0);
            if (pic[j] >= 0) last[pic[j]] = j;
        }
        for (int j = 0; j < n; j++) {
            if (pic[j] >= mx) mx = pic[j] + 1;
            for (; md < mx; md++) c += last[md] >= j;
            if (c > peak) peak = c;
            if (pic[j] >= 0 && last[pic[j]] == j) c--;
        }
        if ((size_t)(peak + DEC_POOL) * fsz > NAL_CAP) too_many(peak + DEC_POOL);
    }
    struct stat sb;
    const unsigned char *raw = NULL;
    if (srcf) {
        int fdr = open(srcf, O_RDONLY);
        if (fdr < 0 || fstat(fdr, &sb) || sb.st_size < (off_t)fsz) die("cannot read the source pictures", 0);
        raw = mmap(NULL, sb.st_size, PROT_READ, MAP_PRIVATE, fdr, 0);
        if (raw == MAP_FAILED) die("cannot map the source pictures", 0);
        for (int j = 0; j < n; j++)
            if ((size_t)(pic[j] + 1) * fsz > (size_t)sb.st_size) die("the frame list names a picture past the source's end", 0);
    }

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
    if (nalf) {
        decode_open(ses, nalf, hevc);
        for (int p = 0; p < MAXF; p++)
            if (last[p] >= 0) { nxt[p] = head[last[p]]; head[last[p]] = p; }
    }

    int pyr = reorder >= 2, dist = ref_dist(bf, reorder, hevc);
    mfxExtCodingOption co = {.Header = {MFX_EXTBUFF_CODING_OPTION, sizeof co}, .PicTimingSEI = MFX_CODINGOPTION_OFF,
                             .AUDelimiter = MFX_CODINGOPTION_OFF, .VuiNalHrdParameters = MFX_CODINGOPTION_OFF};
    mfxExtCodingOption2 co2 = {.Header = {MFX_EXTBUFF_CODING_OPTION2, sizeof co2}, .BRefType = pyr ? MFX_B_REF_PYRAMID : MFX_B_REF_OFF,
                             .ExtBRC = extbrc ? MFX_CODINGOPTION_ON : MFX_CODINGOPTION_UNKNOWN};
    if (trellis && !hevc) co2.Trellis = MFX_TRELLIS_I | MFX_TRELLIS_P | MFX_TRELLIS_B;
    mfxExtCodingOption3 co3 = {.Header = {MFX_EXTBUFF_CODING_OPTION3, sizeof co3}, .EnableQPOffset = MFX_CODINGOPTION_OFF};  /* our QP, not the pyramid's */
    mfxExtVideoSignalInfo vsi = {.Header = {MFX_EXTBUFF_VIDEO_SIGNAL_INFO, sizeof vsi}, .VideoFormat = 5, .VideoFullRange = col[3] > 0,
                                 .ColourDescriptionPresent = 1, .ColourPrimaries = col[0], .TransferCharacteristics = col[1], .MatrixCoefficients = col[2]};
    mfxExtBRC xbrc = {.Header = {MFX_EXTBUFF_BRC, sizeof xbrc}, .pthis = &fr_n, .Init = nop_init, .Reset = nop_init, .Close = nop_close,
                      .GetFrameCtrl = brc_ctrl, .Update = brc_update};
    mfxExtBuffer *ext[5] = {&co.Header, &co2.Header, &co3.Header, &vsi.Header, &xbrc.Header};
    int vsin = col[0] != 2 || col[1] != 2 || col[2] != 2 || col[3] >= 0;
    if (extbrc && !vsin) ext[3] = &xbrc.Header;
    mfxVideoParam par = {.AsyncDepth = 1, .IOPattern = nalf ? MFX_IOPATTERN_IN_VIDEO_MEMORY : MFX_IOPATTERN_IN_SYSTEM_MEMORY, .ExtParam = ext,
                         .NumExtParam = 3 + vsin + extbrc};
    par.mfx.CodecId = hevc ? MFX_CODEC_HEVC : MFX_CODEC_AVC;
    par.mfx.CodecProfile = hevc ? (depth == 10 ? MFX_PROFILE_HEVC_MAIN10 : MFX_PROFILE_HEVC_MAIN) : MFX_PROFILE_AVC_HIGH;
    par.mfx.TargetUsage = tu >= 1 && tu <= 7 ? tu : MFX_TARGETUSAGE_BALANCED;
    par.mfx.RateControlMethod = extbrc ? MFX_RATECONTROL_VBR : MFX_RATECONTROL_CQP;
    if (extbrc) {  /* the numbers are the runtime's HRD and never steer: ExtBRC sets every QP; room for any frame */
        par.mfx.TargetKbps = par.mfx.MaxKbps = 60000;
        par.mfx.BufferSizeInKB = hevc ? 16000 : 8000;
        par.mfx.InitialDelayInKB = hevc ? 8000 : 4000;
    } else par.mfx.QPI = par.mfx.QPP = par.mfx.QPB = 26 + (depth - 8) * 6;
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
    /* GetVideoParam fills only the ext buffers attached to it: the readback shows what the runtime kept */
    mfxExtCodingOption2 gco2 = {.Header = {MFX_EXTBUFF_CODING_OPTION2, sizeof gco2}};
    mfxExtBuffer *gext[1] = {&gco2.Header};
    mfxVideoParam got = {.ExtParam = gext, .NumExtParam = 1};
    need("GetVideoParam", MFXVideoENCODE_GetVideoParam(ses, &got));
    fprintf(stderr, "qsvenc: low power %s, GopRefDist %d, NumRefFrame %d, pyramid %d",
            got.mfx.LowPower == MFX_CODINGOPTION_ON ? "on" : "off", got.mfx.GopRefDist, got.mfx.NumRefFrame, pyr);
    if (trellis) fprintf(stderr, ", trellis %d", (int)gco2.Trellis);
    if (tu) fprintf(stderr, ", tu %d", (int)got.mfx.TargetUsage);
    if (extbrc) fprintf(stderr, ", extbrc %s", gco2.ExtBRC == MFX_CODINGOPTION_ON ? "on" : "off");
    fputc('\n', stderr);
    if (extbrc && gco2.ExtBRC != MFX_CODINGOPTION_ON) die("the runtime did not keep ExtBRC", 0);
    mfxBitstream bs = {0};
    bs.MaxLength = (mfxU32)got.mfx.BufferSizeInKB * 1000 * (got.mfx.BRCParamMultiplier ? got.mfx.BRCParamMultiplier : 1);
    if (bs.MaxLength < fsz) bs.MaxLength = fsz;  /* no picture codes to more than its raw size plus headers */
    if (!(bs.Data = malloc(bs.MaxLength += 65536))) die("alloc", 0);
    FILE *fo = fopen(argv[2], "wb");
    if (!fo) die("cannot open the output", 0);

    mfxFrameSurface1 *grey = NULL;
    if (extbrc) {
        if (!(fr = calloc(n, sizeof *fr))) die("alloc", 0);
        fr_n = n;
        for (int j = 0; j < n; j++) fr[j].budget = bud[j], fr[j].qp = qp[j] < 1 ? 1 : qp[j] > 51 ? 51 : qp[j];
    }
    for (int j = 0; j <= n; j++) {  /* j == n: drain */
        mfxFrameSurface1 *s = NULL;
        int own = 1;  /* a surface of ours to release: not a held decoded picture or the grey one */
        if (j < n) {
            if (nalf && pic[j] >= 0) {
                while (ndec <= pic[j]) {  /* decode up to the picture this frame reads; one no frame reads from here on is let go at once */
                    mfxFrameSurface1 *o = decode_next();
                    if (!o) die("the frame list names a picture past the nal= stream's end", 0);
                    if (last[ndec] >= j) dec[ndec] = o;
                    else o->FrameInterface->Release(o);
                    ndec++;
                }
                s = dec[pic[j]]; own = 0;
            }
            else if (nalf && grey) { s = grey; own = 0; }
            else {
                need("GetSurfaceForEncode", MFXMemory_GetSurfaceForEncode(ses, &s));
                need("Map", s->FrameInterface->Map(s, MFX_MAP_WRITE));
                fill(s, pic[j] < 0 ? NULL : raw + (size_t)pic[j] * fsz);
                need("Unmap", s->FrameInterface->Unmap(s));
                if (nalf) { grey = s; own = 0; }  /* the one flat grey picture, held for every grey rank */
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
            int nbusy = 0;
            do {
                st = MFXVideoENCODE_EncodeFrameAsync(ses, s ? &ctl[j] : NULL, s, &bs, &sp);
                if (st == MFX_WRN_DEVICE_BUSY) busy_wait(&nbusy, "EncodeFrameAsync kept reporting the device busy");
            } while (st == MFX_WRN_DEVICE_BUSY);
            if (st != MFX_ERR_MORE_DATA) need("EncodeFrameAsync", st);
            if (sp) {
                do st = MFXVideoCORE_SyncOperation(ses, sp, 60000); while (st == MFX_WRN_IN_EXECUTION);
                need("SyncOperation", st);
                if (fwrite(bs.Data + bs.DataOffset, 1, bs.DataLength, fo) != bs.DataLength) die("write", 0);
                dlen[naus] = bs.DataLength;
                bs.DataOffset = bs.DataLength = 0;
                naus++;
            }
            if (s || !sp) break;  /* draining: until the encoder has no more */
        }
        if (s && own) s->FrameInterface->Release(s);  /* the encoder holds its own reference */
        if (nalf && j < n)
            for (int p = head[j]; p >= 0; p = nxt[p]) { dec[p]->FrameInterface->Release(dec[p]); dec[p] = NULL; }
    }
    if (fclose(fo)) die("write", 0);
    if (extbrc) {
        char *fp = malloc(strlen(argv[2]) + 4);
        if (!fp) die("alloc", 0);
        sprintf(fp, "%s.fr", argv[2]);
        FILE *ff = fopen(fp, "w");
        int nover = 0, nrec = 0, odd = 0;
        if (!ff) die("cannot open the sidecar", 0);
        for (int j = 0; j < n; j++) {
            fprintf(ff, "%d %d %d %d %d\n", j, fr[j].size, fr[j].fqp, fr[j].nrec, fr[j].over);
            nover += fr[j].over; nrec += fr[j].nrec; odd += j < naus && dlen[j] != fr[j].size;
            if (j < 4 && getenv("QSVENC_DEBUG")) fprintf(stderr, "frame %d: AU %d CodedFrameSize %d\n", j, dlen[j], fr[j].size);
        }
        if (fclose(ff)) die("write", 0);
        fprintf(stderr, "qsvenc: extbrc: %d recodes, %d frames over budget%s\n", nrec, nover, fr_glitch ? ", callback order glitch" : "");
        if (odd || fr_glitch) die("the sidecar does not describe the bitstream (an access unit's size differs from CodedFrameSize, or EncodedOrder is off)", 0);
    }
    if (nalf) {
        mfxFrameSurface1 *o;
        for (int i = 0; i < ndec; i++)
            if (dec[i]) dec[i]->FrameInterface->Release(dec[i]);
        for (; (o = decode_next()); ndec++) o->FrameInterface->Release(o);  /* the rest of the stream: counted, then let go */
        if (!ndec || (npic >= 0 && ndec != npic)) {
            fprintf(stderr, "qsvenc: nal= decoded %d pictures, npic= says %d\n", ndec, npic);
            exit(1);
        }
        free(dc.data);
        if (grey) grey->FrameInterface->Release(grey);
        MFXVideoDECODE_Close(ses);
    }
    MFXVideoENCODE_Close(ses);
    MFXClose(ses);
    MFXUnload(ld);
    if (raw) munmap((void *)raw, sb.st_size);
    vaTerminate(dpy);
    close(fdv);
    fprintf(stderr, "qsvenc: %d pictures in, %d access units out\n", n, naus);
    return naus == n ? 0 : 1;
}
#endif
