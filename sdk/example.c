/* SPDX-License-Identifier: GPL-3.0-or-later
 * Copyright (C) 2026 Michael Hartman
 *
 * example.c - a game's leaderboard from C, with relay.c: QUERY (past the
 * address check) and the PAGE drawn on the screen.
 *
 *     cl65 -t c64 -O -o example-c.prg example.c relay.c
 *
 * It writes the screen directly, so it needs nothing of cc65's console
 * library; a real program would use conio or its own screen code.
 */
#include <string.h>
#include "relay.h"

#define SCREEN ((unsigned char *)0x0400)

/* RACR, X-Racer's code, in ASCII (cc65 makes "RACR" PETSCII) */
static const unsigned char game[4] = {0x52, 0x41, 0x43, 0x52};

static unsigned char row, col;

static void at(unsigned char r) { row = r; col = 0; }

/* ASCII (or C64 text: the screen codes of A-Z 0-9 and punctuation) */
static void put(unsigned char c)
{
    if (c >= 0x61 && c <= 0x7A)
        c -= 0x20;                        /* lower case as upper */
    if (c >= 0x41 && c <= 0x5A)
        c -= 0x40;                        /* A-Z: screen codes 1-26 */
    else if (c < 0x20 || c > 0x5F)
        c = 0x3F;                         /* ? */
    SCREEN[row * 40 + col++] = c;
}

static void text(const unsigned char *s, unsigned char n)
{
    while (n-- && *s)
        put(*s++);
}

static void number(unsigned int v, unsigned char width)
{
    unsigned char d[5], n = 0;
    do {
        d[n++] = '0' + v % 10;
        v /= 10;
    } while (v);
    while (width-- > n)
        put(' ');
    while (n)
        put(d[--n]);
}

static const unsigned char s_title[] = {0x4C,0x45,0x41,0x44,0x45,0x52,0x42,0x4F,0x41,0x52,0x44,0x20,0}; /* LEADERBOARD */
static const unsigned char s_nouci[] = {0x4E,0x4F,0x20,0x43,0x4F,0x4D,0x4D,0x41,0x4E,0x44,0x20,0x49,0x4E,0x54,
                                        0x45,0x52,0x46,0x41,0x43,0x45,0};      /* NO COMMAND INTERFACE */
static const unsigned char s_noans[] = {0x4E,0x4F,0x20,0x41,0x4E,0x53,0x57,0x45,0x52,0};  /* NO ANSWER */
static const unsigned char s_players[] = {0x20,0x50,0x4C,0x41,0x59,0x45,0x52,0x53,0};     /* " PLAYERS" */

int main(void)
{
    unsigned char i, rows;
    const unsigned char *r;

    memset(SCREEN, ' ', 1000);
    at(0);
    text(s_title, 20);
    text(game, 4);
    if (relay_init()) {
        at(2);
        text(s_nouci, 40);
        return 1;
    }
    memcpy(relay_game, game, 4);          /* relay_name: VICX.ID's, for our own row */
    if (relay_ask(relay_query(0), 0x50) || relay_rxlen < 23) {   /* P: PAGE */
        at(2);
        text(s_noans, 40);
        relay_close();
        return 1;
    }
    relay_close();
    at(1);
    number(RELAY_WORD(relay_rx + 2), 1);  /* PAGE: page, total (2), rows, rows x 18, own */
    text(s_players, 20);
    rows = relay_rx[4];
    if (rows > 10 || 5 + 18 * rows > relay_rxlen)     /* (a damaged PAGE: show none) */
        rows = 0;
    for (i = 0; i < rows; ++i) {
        r = relay_rx + 5 + 18 * i;        /* rank (2), name (8), wins, score, other, matches */
        at(3 + i);
        number(RELAY_WORD(r), 3);
        put(' ');
        text(r + 2, 8);
        col = 14;
        number(RELAY_WORD(r + 10), 5);    /* wins */
        number(RELAY_WORD(r + 12), 6);    /* score */
        number(RELAY_WORD(r + 14), 6);    /* other */
        number(RELAY_WORD(r + 16), 6);    /* matches */
    }
    return 0;
}
