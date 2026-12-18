/* vopenc: encode y4m (stdin) with libavcodec, forcing each frame's picture type and quantizer from a ctl file.
 * usage: vopenc <ctl> <out> [key=value ...] < in.y4m   (ctl lines: "<idx> <I|P|B> <q 1-31> [<k 1-8>]", display order)
 * k multiplies the frame's lambda at q 31, where the quantizer cannot rise: rate-distortion block decisions (mbd=2)
 * then drop residual and motion vectors for fewer bits (a B VOP ends as direct-mode blocks, 1 bit each). No more
 * than 8: a B VOP is at that floor by then, and from about 16 the sizes stop falling as k rises.
 * out = per packet, coded order: [u32 BE size][u8 type][u32 BE pts][payload]; extradata -> <out>.extra
 * intra_matrix= / inter_matrix= take 64 comma-separated values in raster order (mpeg_quant=1 uses them) */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <libavcodec/avcodec.h>
#include <libavutil/macros.h>
#include <libavutil/opt.h>
#include <libavutil/intreadwrite.h>

#define MAXF 100000
static char ctype[MAXF]; static int cq[MAXF], cord[MAXF], nctl; static float ck[MAXF];
static AVCodecContext *ctx; static AVPacket *pkt; static FILE *fo;
static int npkt, nbytes, mek;  /* mek: LAB BRANCH ONLY (AVS_MEK) */

static void die(const char *what, int err) {
    char b[128] = "";
    if (err) av_strerror(err, b, sizeof b);
    fprintf(stderr, "vopenc: %s: %s\n", what, b);
    exit(1);
}
/* 64 comma-separated 1..255 values into a fresh av_malloc'd matrix */
static uint16_t *parse_matrix(const char *v) {
    uint16_t *m = av_malloc(64 * sizeof *m);
    char *e;
    if (!m) die("matrix alloc", 0);
    for (int i = 0; i < 64; i++) {
        long x = strtol(v, &e, 10);
        if (e == v || x < 1 || x > 255 || (i < 63 && *e != ',') || (i == 63 && *e)) die("matrix needs 64 comma-separated values 1-255", 0);
        m[i] = x; v = e + 1;
    }
    return m;
}
static void put32(unsigned v) { fputc(v >> 24, fo); fputc(v >> 16, fo); fputc(v >> 8, fo); fputc(v, fo); }

/* libavcodec at a fixed qscale searches a picture's motion with the lambda of the picture coded before it: a B VOP
 * with a P's low lambda (costly vectors), and the P after a B at q 31 times k with a lambda so high it finds no
 * motion and grows. Each call codes at most one picture, the next in coded order: scale its search back to its own q. */
static void me_lambda(void) {
    if (npkt < 1 || npkt >= nctl) return;
    int cur = cord[npkt], prev = cord[npkt - 1], r;
    if ((r = av_opt_set_int(ctx, "mepc", 256 * cq[cur] * (mek ? ck[cur] : 1) / (cq[prev] * ck[prev]) + 0.5, AV_OPT_SEARCH_CHILDREN)) < 0) die("mepc", r);
}

static void drain(void) {
    int r;
    while (me_lambda(), (r = avcodec_receive_packet(ctx, pkt)) >= 0) {
        char t = '?'; int q = -1; size_t sz;
        const uint8_t *sd = av_packet_get_side_data(pkt, AV_PKT_DATA_QUALITY_STATS, &sz);
        if (sd && sz >= 5) { q = AV_RL32(sd) / FF_QP2LAMBDA; t = av_get_picture_type_char(sd[4]); }
        fprintf(stderr, "pkt %d pts %lld type %c q %d size %d st %.400s", npkt, (long long)pkt->pts, t, q, pkt->size,
                ctx->stats_out && *ctx->stats_out ? ctx->stats_out : "-\n");  /* st: LAB BRANCH ONLY (AVS_STATS) */
        put32(pkt->size); fputc(t, fo); put32((unsigned)pkt->pts);
        fwrite(pkt->data, 1, pkt->size, fo);
        npkt++; nbytes += pkt->size;
        av_packet_unref(pkt);
    }
    if (r != AVERROR(EAGAIN) && r != AVERROR_EOF) die("receive_packet", r);
}

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: vopenc <ctl> <out> [key=value ...] < in.y4m\n"); return 2; }
    int n = 0, run = 0, maxb = 0, r, bf = -1, nb = 0, nc = 0;
    const char *codec = "mpeg4";
    char line[1024];

    FILE *fc = fopen(argv[1], "r");
    if (!fc) die("open ctl", 0);
    while (fgets(line, sizeof line, fc)) {
        int idx, q; float k = 1; char t;
        if (sscanf(line, "%d %c %d %f", &idx, &t, &q, &k) < 3 || idx != n || n >= MAXF || !strchr("IPB", t) || q < 1 || q > 31
            || k < 1 || k > 8 || (k > 1 && q != 31))
            die("bad ctl line (idx must be 0,1,2.. in order; k 1-8, above 1 only at q 31)", 0);
        ctype[n] = t; cq[n] = q; ck[n] = k;
        /* coded order: an anchor, then the B frames shown before it */
        if (t == 'B') nb++; else { cord[nc++] = n; while (nb) cord[nc++] = n - nb--; }
        n++;
        run = t == 'B' ? run + 1 : 0; if (run > maxb) maxb = run;
    }
    fclose(fc);
    while (nb) cord[nc++] = n - nb--;
    nctl = n;

    int W = 0, H = 0, fn = 0, fd = 1, tres = 0, tinc = 1;
    if (!fgets(line, sizeof line, stdin) || strncmp(line, "YUV4MPEG2", 9)) die("not a y4m stream", 0);
    for (char *p = strtok(line + 9, " \n"); p; p = strtok(NULL, " \n")) {
        if (*p == 'W') W = atoi(p + 1);
        else if (*p == 'H') H = atoi(p + 1);
        else if (*p == 'F') sscanf(p + 1, "%d:%d", &fn, &fd);
        else if (*p == 'C' && strncmp(p + 1, "420", 3)) die("only 4:2:0 y4m supported", 0);
    }
    if (W <= 0 || H <= 0 || fn <= 0 || fd <= 0) die("y4m header lacks W/H/F", 0);

    for (int i = 3; i < argc; i++) if (!strncmp(argv[i], "codec=", 6)) codec = argv[i] + 6;
    const AVCodec *c = avcodec_find_encoder_by_name(codec);
    if (!c) die("no such encoder", AVERROR_ENCODER_NOT_FOUND);
    ctx = avcodec_alloc_context3(c);
    ctx->width = W; ctx->height = H; ctx->pix_fmt = AV_PIX_FMT_YUV420P;
    ctx->time_base = (AVRational){fd, fn}; ctx->framerate = (AVRational){fn, fd};   /* tb= below overrides */
    ctx->gop_size = 600;
    ctx->flags |= AV_CODEC_FLAG_QSCALE;
    /* never let the encoder pick types: fixed-count B strategy (0) is overridden by our per-frame types, scene cut off */
    if ((r = av_opt_set_int(ctx, "b_strategy", 0, AV_OPT_SEARCH_CHILDREN)) < 0) die("b_strategy", r);
    if ((r = av_opt_set_int(ctx, "sc_threshold", 1000000000, AV_OPT_SEARCH_CHILDREN)) < 0) die("sc_threshold", r);
    for (int i = 3; i < argc; i++) {
        char *eq = strchr(argv[i], '=');
        if (!eq) die("option must be key=value", 0);
        *eq = 0;
        if (!strcmp(argv[i], "codec")) continue;
        if (!strcmp(argv[i], "bf")) { bf = atoi(eq + 1); continue; }
        /* tb=<res>/<inc>: the VOL's time resolution and the pts step per frame */
        if (!strcmp(argv[i], "tb")) {
            if (sscanf(eq + 1, "%d/%d", &tres, &tinc) != 2 || tres < 1 || tres > 65535 || tinc < 1) die("bad tb", 0);
            ctx->time_base = (AVRational){1, tres}; ctx->framerate = (AVRational){tres, tinc}; continue; }
        if (!strcmp(argv[i], "intra_matrix")) { ctx->intra_matrix = parse_matrix(eq + 1); continue; }
        if (!strcmp(argv[i], "inter_matrix")) { ctx->inter_matrix = parse_matrix(eq + 1); continue; }
        /* vtag is an ffmpeg CLI option, not an AVOption: set the fourcc on the context the way the CLI does */
        if (!strcmp(argv[i], "vtag")) { const char *v = eq + 1; if (strlen(v) != 4) die("vtag must be 4 chars", 0);
            ctx->codec_tag = MKTAG(v[0], v[1], v[2], v[3]); continue; }
        if ((r = av_opt_set(ctx, argv[i], eq + 1, AV_OPT_SEARCH_CHILDREN)) < 0) die(argv[i], r);
    }
    ctx->max_b_frames = bf >= 0 ? bf : maxb;
    if (getenv("AVS_STATS")) ctx->flags |= AV_CODEC_FLAG_PASS1;  /* LAB BRANCH ONLY: per-picture bit split */
    mek = getenv("AVS_MEK") != NULL;  /* LAB BRANCH ONLY: motion search at the picture's own multiplied lambda */
    if ((r = avcodec_open2(ctx, c, NULL)) < 0) die("avcodec_open2", r);

    fo = fopen(argv[2], "wb");
    if (!fo) die("open out", 0);
    if (ctx->extradata_size) {
        snprintf(line, sizeof line, "%s.extra", argv[2]);
        FILE *fx = fopen(line, "wb");
        if (!fx) die("open extra", 0);
        fwrite(ctx->extradata, 1, ctx->extradata_size, fx); fclose(fx);
    }
    pkt = av_packet_alloc();
    AVFrame *fr = av_frame_alloc();
    fr->format = ctx->pix_fmt; fr->width = W; fr->height = H;
    if ((r = av_frame_get_buffer(fr, 0)) < 0) die("frame buffer", r);

    int idx = 0;
    while (fgets(line, sizeof line, stdin)) {   /* "FRAME[ params]\n" */
        if (strncmp(line, "FRAME", 5)) die("bad y4m frame marker", 0);
        if (idx >= n) die("more frames than ctl lines", 0);
        if ((r = av_frame_make_writable(fr)) < 0) die("make_writable", r);
        for (int p = 0; p < 3; p++) {
            int w = p ? (W + 1) / 2 : W, h = p ? (H + 1) / 2 : H;
            for (int y = 0; y < h; y++)
                if (fread(fr->data[p] + (size_t)y * fr->linesize[p], 1, w, stdin) != (size_t)w) die("short y4m frame", 0);
        }
        fr->pts = (int64_t)idx * tinc;
        fr->pict_type = ctype[idx] == 'I' ? AV_PICTURE_TYPE_I : ctype[idx] == 'P' ? AV_PICTURE_TYPE_P : AV_PICTURE_TYPE_B;
        fr->quality = cq[idx] * FF_QP2LAMBDA * ck[idx];
        if (ctype[idx] == 'I') fr->flags |= AV_FRAME_FLAG_KEY; else fr->flags &= ~AV_FRAME_FLAG_KEY;
        me_lambda();
        if ((r = avcodec_send_frame(ctx, fr)) < 0) die("send_frame", r);
        drain();
        idx++;
    }
    me_lambda();
    if ((r = avcodec_send_frame(ctx, NULL)) < 0) die("flush", r);
    drain();
    fclose(fo);
    fprintf(stderr, "summary: frames_in %d ctl %d packets %d bytes %d max_b_frames %d\n", idx, n, npkt, nbytes, ctx->max_b_frames);
    return npkt == idx ? 0 : 1;
}
