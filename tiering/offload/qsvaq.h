/* qsvaq: the per-macroblock QP map of qsvenc (aq=S): no encoder types, so tests/qsvaq_test.c checks it alone. */
#ifndef QSVAQ_H
#define QSVAQ_H
#include <math.h>
#include <stddef.h>

/* The map for one 8-bit luma plane (w x h, rows w apart) into out[ceil(w/16) * ceil(h/16)], one QP per 16x16 block, for
 * a picture coded at QP q. A block's d = round(s * (log2(variance + 1) - the picture's mean)): busier blocks take a
 * higher QP, flat ones a lower. Every QP then moves by one shift so the mean of 2^(-QP/6) (bytes) stays the q
 * picture's, and lands in [max(10, q - clamp), min(51, q + clamp)]. A flat picture gives q everywhere. */
static void qsvaq_map(const unsigned char *y, int w, int h, double s, int q, int clamp, unsigned char *out) {
    int bw = (w + 15) / 16, bh = (h + 15) / 16, nb = bw * bh;
    double l[nb], sum = 0, grow = 0;
    int d[nb];
    for (int b = 0; b < nb; b++) {
        int x0 = b % bw * 16, y0 = b / bw * 16, x1 = x0 + 16 < w ? x0 + 16 : w, y1 = y0 + 16 < h ? y0 + 16 : h;
        double a = 0, a2 = 0, c = (double)(x1 - x0) * (y1 - y0);
        for (int r = y0; r < y1; r++)
            for (int x = x0; x < x1; x++) { double v = y[(size_t)r * w + x]; a += v; a2 += v * v; }
        l[b] = log2(a2 / c - a * a / (c * c) + 1);
        sum += l[b];
    }
    for (int b = 0; b < nb; b++) {
        d[b] = (int)lround(s * (l[b] - sum / nb));
        grow += pow(2, -d[b] / 6.0);
    }
    double shift = 6 * log2(grow / nb);  /* mean of 2^(-(d + shift)/6) is 1 */
    int lo = q - clamp > 10 ? q - clamp : 10, hi = q + clamp < 51 ? q + clamp : 51;
    if (hi < lo) hi = lo;
    for (int b = 0; b < nb; b++) {
        int v = (int)lround(q + d[b] + shift);
        out[b] = v < lo ? lo : v > hi ? hi : v;
    }
}

/* qsvenc's fine=1 map: nb blocks for a frame at the fractional QP qf. Blocks take floor(qf) + 1 where a golden-ratio hash of
 * the block number is under the fraction, else floor(qf): the share is the fraction, spread evenly, whatever the picture. */
static void qsvfine_map(int nb, double qf, unsigned char *out) {
    int lo = (int)floor(qf);
    double p = qf - lo;
    for (int b = 0; b < nb; b++) {
        int v = lo + (fmod(b * 0.6180339887498949, 1.0) < p);
        out[b] = v < 10 ? 10 : v > 51 ? 51 : v;
    }
}
#endif
