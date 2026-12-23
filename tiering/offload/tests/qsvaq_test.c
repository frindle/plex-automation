/* qsvaq_test: the map's arithmetic without an encoder (run by test_qsvaq.py): prints OK or exits 1 */
#include <stdio.h>
#include <stdlib.h>
#include "../qsvaq.h"

#define CHECK(c) do { if (!(c)) { fprintf(stderr, "failed: %s\n", #c); return 1; } } while (0)

int main(void) {
    enum { W = 64, H = 32, NB = 8 };
    unsigned char y[W * H], m[NB];
    for (int i = 0; i < W * H; i++) y[i] = 100;
    qsvaq_map(y, W, H, 2.0, 30, 6, m);  /* a constant picture: q everywhere */
    for (int b = 0; b < NB; b++) CHECK(m[b] == 30);
    srand(1);  /* the left half noisy, the right flat */
    for (int r = 0; r < H; r++) for (int x = 0; x < W / 2; x++) y[r * W + x] = rand() & 255;
    qsvaq_map(y, W, H, 2.0, 30, 6, m);
    CHECK(m[3] < m[0] && m[3] < 30 && m[0] > 30);
    for (int b = 0; b < NB; b++) CHECK(m[b] >= 24 && m[b] <= 36);
    qsvaq_map(y, W, H, 2.0, 30, 1, m);  /* the clamp */
    for (int b = 0; b < NB; b++) CHECK(m[b] >= 29 && m[b] <= 31);
    qsvaq_map(y, W, H, 8.0, 5, 6, m);  /* never below 10 */
    for (int b = 0; b < NB; b++) CHECK(m[b] >= 10 && m[b] <= 11);
    qsvaq_map(y, W, H, 8.0, 50, 6, m);  /* never above 51 */
    for (int b = 0; b < NB; b++) CHECK(m[b] <= 51);
    qsvaq_map(y, W, H, 1.0, 30, 40, m);  /* size neutral: the mean of 2^(-QP/6) stays q's, within rounding */
    double g = 0;
    for (int b = 0; b < NB; b++) g += pow(2, -(m[b] - 30) / 6.0);
    CHECK(fabs(g / NB - 1) < 0.1);
    unsigned char o[6];  /* a 40x24 picture has 3x2 blocks, the edge ones partial */
    qsvaq_map(y, 40, 24, 2.0, 30, 6, o);
    for (int b = 0; b < 6; b++) CHECK(o[b] >= 24 && o[b] <= 36);
    unsigned char f[1000];  /* fine: the fraction's share of blocks at the next QP, all inside [lo, lo + 1] */
    qsvfine_map(1000, 27.25, f);
    int hi = 0;
    for (int b = 0; b < 1000; b++) { CHECK(f[b] == 27 || f[b] == 28); hi += f[b] == 28; }
    CHECK(hi > 230 && hi < 270);
    qsvfine_map(1000, 27.0, f);
    for (int b = 0; b < 1000; b++) CHECK(f[b] == 27);
    puts("OK");
    return 0;
}
