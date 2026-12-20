/* SPDX-License-Identifier: GPL-3.0-or-later
 * Copyright (C) 2026 Michael Hartman
 *
 * relay.h - talk to the C64 relay (docs/guide.md) from C, with cc65: the
 * Ultimate's command interface, a UDP socket to the relay, the messages of
 * protocol version 5, and VICX.ID / VICX.RLY. The same as relay.inc for
 * assembly.
 *
 *     if (relay_init()) ...               no command interface
 *     memcpy(relay_game, code, 4);        your game's code, ASCII bytes:
 *                                         {0x41, 0x42, 0x43, 0x44} for ABCD
 *     if (relay_open()) ...               no network
 *     relay_send(relay_hello());          a message built in relay_tx
 *     n = relay_recv();                   0: nothing waits; else relay_rx[0..n-1]
 *
 * relay_init reads VICX.RLY (host[:port], beside VICX.ID; it replaces the
 * built-in relay) and VICX.ID (the name and token the player registered, into
 * relay_name and relay_token; relay_idok = 1 when there was one).
 *
 * Requests answered once (REGISTER, QUERY, GAMES) go through relay_ask, which
 * resends them and answers the address check: a CHALLENGE's cookie is kept in
 * relay_cookie and the request sent again. In a lobby and a match a program
 * sends and reads itself; relay_recv keeps a CHALLENGE's cookie too, so the
 * next relay_hello carries it.
 *
 * A match's input is RELAY_INPUT bytes a player a step: 1 (the default), 2
 * or 4, as the game is registered (build everything with -DRELAY_INPUT=2 for
 * 2). The relay clears the first byte's top bit ($FF is RELAY_ABSENT). A STEPS
 * row is RELAY_ROWLEN bytes: each slot's input in turn. relay_recv waits 40 ms
 * on an Ultimate when nothing is there: time a game by a clock, not by reads.
 *
 * Build with cl65 -t c64 ... relay.c. Text in relay_game, relay_name and the
 * like is ASCII (as the relay sends it): cc65's c64 target turns string
 * literals into PETSCII, so write codes and names as bytes (as example.c does).
 */
#ifndef RELAY_H
#define RELAY_H

#define RELAY_VERSION   5
#ifndef RELAY_INPUT
#define RELAY_INPUT     1                 /* input bytes a player a step: 1, 2 or 4 */
#endif
#if RELAY_INPUT != 1 && RELAY_INPUT != 2 && RELAY_INPUT != 4
#error "RELAY_INPUT: 1, 2 or 4"
#endif
#define RELAY_ROWLEN    (4 * RELAY_INPUT) /* a STEPS row */
#define RELAY_PORT      6465

/* the fields of the messages (set these) */
extern unsigned char relay_game[4];       /* the game's code */
extern unsigned char relay_name[8];       /* the player's name, $00-padded */
extern unsigned char relay_group[4];      /* a group code, $00s for quick match */
extern unsigned char relay_token[8];      /* the name's token, $00s for a guest */
extern unsigned char relay_cookie[8];     /* the address check's (kept by relay_recv) */
extern unsigned char relay_idok;          /* 1: VICX.ID gave name and token */

/* the datagrams */
extern unsigned char relay_tx[128];       /* what relay_send and relay_ask send */
extern unsigned char relay_rx[256];       /* what relay_recv got */
extern unsigned char relay_rxlen;

unsigned char relay_init(void);           /* 0 ready; 1 no command interface */
void relay_host(const char *host, unsigned int port);   /* another relay (ASCII host) */
unsigned char relay_open(void);           /* 0 open; 1 no network */
void relay_close(void);
unsigned char relay_send(unsigned char len);              /* 0 sent */
unsigned char relay_recv(void);           /* the datagram's length, 0 none */
unsigned char relay_ask(unsigned char len, unsigned char want);  /* 0: answered, in relay_rx */
void relay_tick(void);                    /* about 10 ms (the raster) */

/* the messages, built in relay_tx: each returns the length */
unsigned char relay_hello(void);
unsigned char relay_input(unsigned int next, const unsigned char *in, unsigned int sumstep, unsigned int sum);
                                          /* in: RELAY_INPUT bytes */
unsigned char relay_size_ok(void);        /* 1: START in relay_rx is for RELAY_INPUT */
unsigned char relay_result(unsigned int step, unsigned char winner,
                           const unsigned char score[4], const unsigned char other[4]);
unsigned char relay_bye(void);
unsigned char relay_register(void);
unsigned char relay_query(unsigned char page);

#define RELAY_NO_SUM 0xFFFFu
#define RELAY_ABSENT 0xFF

/* little-endian words in a message */
#define RELAY_WORD(p) ((unsigned int)(p)[0] | ((unsigned int)(p)[1] << 8))

#endif
