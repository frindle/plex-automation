/* Unit test of qsvenc.c's per-frame fitting (brc_decide), no GPU: a frame whose size falls 2^(1/6) a QP step is driven
 * the way the runtime drives it (a BIG or SMALL recodes at the QP asked for), and the end state is checked. */
#define QSVENC_NO_MAIN
#include "../qsvenc.c"

static double S0;
static int model(int qp) { return (int)(S0 * pow(2.0, -(qp - 26) / 6.0)); }

/* the frame's attempts as the runtime would run them: returns the attempts made, *fin the shipped attempt */
static int drive(Fr *f, int *fin) {
    int tries = 0, nq;
    for (;;) {
        int r = brc_decide(f, model(f->qp), tries, &nq);
        tries++;
        if (r == BR_OK || tries > 40) break;
        if (r == BR_SMALL && tries - 1 > 2) break;  /* the runtime pads instead of recoding a SMALL after the 2nd repack */
        f->qp = nq;
    }
    *fin = f->qp;
    return tries;
}
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); return 1; } } while (0)

int main(void) {
    int fin;
    fr_cap = 6; fr_fill = 0.85;
    for (int budget = 500; budget < 400000; budget = budget * 7 / 5) {
        for (int q0 = 14; q0 <= 40; q0 += 5) {
            S0 = 300000;
            Fr f = {.budget = budget, .qp = q0};
            int t = drive(&f, &fin);
            if (model(q0) > budget && model(50) <= budget) {  /* reachable: ends on a fit, at the QP the sidecar names */
                CHECK(!f.over && f.size <= budget && fin == f.fqp && f.size == model(fin));
                CHECK(t <= fr_cap + 2);
            }
            if (model(q0) <= budget) CHECK(!f.over && fin == q0 && f.nrec == 0);  /* a fit at start stays: no SMALL without a BIG */
            CHECK(!(f.over && f.qp < 51 && model(f.qp) <= budget));
        }
    }
    S0 = 3e9;  /* never fits, even at 51: accepted over, and never a BIG at 51 */
    Fr g = {.budget = 100, .qp = 40};
    int nq, r, tries = 0;
    do { r = brc_decide(&g, model(g.qp), tries++, &nq); if (r == BR_BIG) g.qp = nq; CHECK(!(r == BR_BIG && g.qp > 51)); } while (r != BR_OK && tries < 40);
    CHECK(g.over && g.fqp <= 51 && r == BR_OK);
    Fr h = {.budget = 100, .qp = 51};
    CHECK(brc_decide(&h, 5000, 0, &nq) == BR_OK && h.over);
    S0 = 100000;  /* BIG then low fill: one SMALL, between the highest QP known over and this one */
    Fr s = {.budget = 30000, .qp = 26};
    drive(&s, &fin);
    CHECK(s.small <= 1 && !s.over && s.size <= 30000);
    /* AVC with a pyramid never asks for more than 8 (the runtime then writes a reorder depth of 1); HEVC needs its whole run */
    CHECK(ref_dist(3, 2, 0) == 4 && ref_dist(7, 2, 0) == 8 && ref_dist(8, 2, 0) == 8 && ref_dist(16, 3, 0) == 8);
    CHECK(ref_dist(16, 1, 0) == 17 && ref_dist(0, 0, 0) == 1 && ref_dist(1, 2, 0) == 4 && ref_dist(15, 2, 1) == 16);
    printf("ok\n");
    return 0;
}
