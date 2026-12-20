/* SPDX-License-Identifier: GPL-3.0-or-later
 * Copyright (C) 2026 Michael Hartman
 *
 * relay.c - the relay from C (relay.h says how to use it).
 */
#include <string.h>
#include "relay.h"

/* Letters are written as numbers: cc65's c64 target would turn 'A' into PETSCII,
   and the relay speaks ASCII. Digits and punctuation are the same in both. */

#define UCTRL (*(volatile unsigned char *)0xDF1C)
#define UCMD  (*(volatile unsigned char *)0xDF1D)
#define URESP (*(volatile unsigned char *)0xDF1E)
#define USTAT (*(volatile unsigned char *)0xDF1F)
#define RASTER (*(volatile unsigned char *)0xD012)

#define T_DOS 0x01
#define T_NET 0x03
#define TRIES 8
#define POLLS 40
#define HOSTMAX 63

unsigned char relay_game[4], relay_name[8], relay_group[4], relay_token[8], relay_cookie[8];
unsigned char relay_idok;
unsigned char relay_tx[128], relay_rx[256], relay_rxlen;

static unsigned char cbuf[136];           /* a command */
static unsigned char rbuf[256];           /* its reply */
static unsigned char rlen;
static char sbuf[16];                     /* its status */
static unsigned char sock, isopen;
static unsigned char host[HOSTMAX + 1];
static unsigned int port = RELAY_PORT;

/* ASCII, whatever the compiler does to string literals */
static const unsigned char a_host[] = {0x61,0x72,0x65,0x6E,0x61,0x2E,0x6E,0x65,0x62,0x75,0x6C,0x61,0x73,0x6C,0x65,0x75,0x74,0x68,0x2E,0x63,0x6F,0x6D,0};   /* arena.nebulasleuth.com */
static const unsigned char a_sd[] = {0x2F,0x53,0x44,0},                         /* /SD */
                           a_usb0[] = {0x2F,0x55,0x73,0x62,0x30,0},             /* /Usb0 */
                           a_usb1[] = {0x2F,0x55,0x73,0x62,0x31,0};             /* /Usb1 */
static const unsigned char a_id[] = {0x56,0x49,0x43,0x58,0x2E,0x49,0x44,0},     /* VICX.ID */
                           a_rly[] = {0x56,0x49,0x43,0x58,0x2E,0x52,0x4C,0x59,0}; /* VICX.RLY */

void relay_tick(void)
{
    while (RASTER == 0) ;
    while (RASTER != 0) ;
}

static void reset(void)
{
    unsigned int n = 0;
    UCTRL = 0x04 | 0x08;                  /* abort, clear the error */
    while ((UCTRL & 0x30) && --n) ;
}

/* the command cbuf[0..len-1] to its end: the reply in rbuf (rlen), the status in
   sbuf. 1: no end in about 20 s (aborted). */
static unsigned char cmd(unsigned char len)
{
    unsigned char i;
    unsigned long n = 0;
    for (i = 0; i < len; ++i)
        UCMD = cbuf[i];
    UCTRL = 0x01;
    while ((UCTRL & 0x01) || (UCTRL & 0x30) == 0x10) {
        if (++n == 400000UL) {
            reset();
            rlen = 0;
            sbuf[0] = 0;
            return 1;
        }
    }
    if (UCTRL & 0x08)
        UCTRL = 0x08;
    rlen = 0;
    while (UCTRL & 0x80) {
        i = URESP;
        if (rlen != 255)
            rbuf[rlen++] = i;
    }
    i = 0;
    while (UCTRL & 0x40) {
        sbuf[i] = USTAT;
        if (i < 15)
            ++i;
    }
    sbuf[i] = 0;
    if (UCTRL & 0x30) {                   /* acknowledge */
        UCTRL = 0x02;
        i = 0;
        while ((UCTRL & 0x02) && --i) ;
    }
    return 0;
}

/* a DOS command: 0 when its status is 00 */
static unsigned char dos(unsigned char len)
{
    return cmd(len) || sbuf[0] != '0' || sbuf[1] != '0';
}

static unsigned char dos2(unsigned char op, const unsigned char *arg, unsigned char mode)
{
    unsigned char n = 2;
    cbuf[0] = T_DOS;
    cbuf[1] = op;
    if (mode)
        cbuf[n++] = mode;
    while (*arg)
        cbuf[n++] = *arg++;
    return dos(n);
}

/* the file name opened to read, in /SD, else /Usb0, else /Usb1, else home */
static unsigned char fopen_read(const unsigned char *name)
{
    static const unsigned char *const dirs[] = {a_sd, a_usb0, a_usb1, 0};
    unsigned char i;
    for (i = 0; i < 4; ++i) {
        if (dirs[i]) {
            if (dos2(0x11, dirs[i], 0))
                continue;
        } else {
            cbuf[0] = T_DOS;
            cbuf[1] = 0x17;               /* home */
            if (dos(2))
                continue;
        }
        if (!dos2(0x02, name, 0x01))
            return 0;
    }
    return 1;
}

static void fread_n(unsigned char n)
{
    cbuf[0] = T_DOS;
    cbuf[1] = 0x04;
    cbuf[2] = n;
    cbuf[3] = 0;
    rlen = 0;
    cmd(4);
}

static void fclose_(void)
{
    cbuf[0] = T_DOS;
    cbuf[1] = 0x03;
    dos(2);
}

static unsigned char namechar(unsigned char c)
{
    return c == '-' || (c >= '0' && c <= '9') || (c >= 0x41 && c <= 0x5A)   /* A-Z */;
}

static void load_id(void)
{
    unsigned char i;
    relay_idok = 0;
    if (fopen_read(a_id))
        return;
    fread_n(16);
    if (rlen >= 16 && namechar(rbuf[0])) {
        for (i = 1; i < 8 && rbuf[i] && namechar(rbuf[i]); ++i) ;
        while (i < 8 && !rbuf[i])
            ++i;
        if (i == 8) {
            memcpy(relay_name, rbuf, 8);
            memcpy(relay_token, rbuf + 8, 8);
            relay_idok = 1;
        }
    }
    fclose_();
}

/* VICX.RLY: host[:port] (a UTF-8 mark and leading spaces passed) */
static void parse_rly(void);

static void load_rly(void)
{
    if (fopen_read(a_rly))
        return;
    fread_n(80);
    parse_rly();                          /* (before the close: it replaces rbuf) */
    fclose_();
}

static void parse_rly(void)
{
    unsigned char i = 0, s, n;
    unsigned long p;
    if (rlen >= 3 && rbuf[0] == 0xEF && rbuf[1] == 0xBB && rbuf[2] == 0xBF)
        i = 3;
    while (i < rlen && (rbuf[i] == ' ' || rbuf[i] == 9))
        ++i;
    s = i;
    while (i < rlen && rbuf[i] != ':' && rbuf[i] >= '!') {
        if (rbuf[i] >= 0x7F)
            return;
        ++i;
    }
    n = i - s;
    if (n == 0 || n > HOSTMAX)
        return;
    p = RELAY_PORT;
    if (i < rlen && rbuf[i] == ':') {
        ++i;
        p = 0;
        if (i >= rlen || rbuf[i] < '!')
            return;
        while (i < rlen && rbuf[i] >= '!') {
            if (rbuf[i] < '0' || rbuf[i] > '9')
                return;
            p = p * 10 + (rbuf[i] - '0');
            if (p > 65535UL)
                return;
            ++i;
        }
        if (p == 0)
            return;
    }
    memcpy(host, rbuf + s, n);
    host[n] = 0;
    port = (unsigned int)p;
}

unsigned char relay_init(void)
{
    if (UCMD != 0xC9)
        return 1;
    if (!host[0])
        strcpy((char *)host, (const char *)a_host);
    reset();
    cbuf[0] = T_NET;
    cbuf[1] = 0x01;                       /* IDENTIFY (the first command can fail) */
    cmd(2);
    load_rly();
    load_id();
    return 0;
}

void relay_host(const char *h, unsigned int p)
{
    strncpy((char *)host, h, HOSTMAX);
    host[HOSTMAX] = 0;
    port = p;
}

unsigned char relay_open(void)
{
    unsigned char t, n;
    if (isopen)
        return 0;
    for (t = 0; t < 3; ++t) {
        cbuf[0] = T_NET;
        cbuf[1] = 0x08;                   /* UDP: the port, the host, 0 */
        cbuf[2] = port & 0xFF;
        cbuf[3] = port >> 8;
        for (n = 0; host[n]; ++n)
            cbuf[4 + n] = host[n];
        cbuf[4 + n] = 0;
        if (!dos(5 + n)) {
            sock = rbuf[0];
            isopen = 1;
            return 0;
        }
        reset();
    }
    return 1;
}

void relay_close(void)
{
    if (!isopen)
        return;
    cbuf[0] = T_NET;
    cbuf[1] = 0x09;
    cbuf[2] = sock;
    cmd(3);
    isopen = 0;
}

unsigned char relay_send(unsigned char len)
{
    cbuf[0] = T_NET;
    cbuf[1] = 0x11;                       /* WRITE: the socket, the data */
    cbuf[2] = sock;
    memcpy(cbuf + 3, relay_tx, len);
    return cmd(3 + len);
}

unsigned char relay_recv(void)
{
    cbuf[0] = T_NET;
    cbuf[1] = 0x10;                       /* READ: the socket, the most (2) */
    cbuf[2] = sock;
    cbuf[3] = 250;
    cbuf[4] = 0;
    relay_rxlen = 0;
    if (cmd(5) || rlen < 3 || rbuf[1] || !rbuf[0] || rbuf[0] > 250 || rbuf[0] + 2 > rlen)
        return 0;
    relay_rxlen = rbuf[0];
    memcpy(relay_rx, rbuf + 2, relay_rxlen);
    if (relay_rx[0] == 0x43 &&  /* C */ relay_rxlen == 9)
        memcpy(relay_cookie, relay_rx + 1, 8);
    return relay_rxlen;
}

unsigned char relay_ask(unsigned char len, unsigned char want)
{
    unsigned char t, p;
    if (relay_open())
        return 1;
    for (t = 0; t < TRIES; ++t) {
        memcpy(relay_tx + len - 8, relay_cookie, 8);
        if (relay_send(len))
            return 1;
        for (p = 0; p < POLLS; ++p) {
            if (relay_recv()) {
                if (relay_rx[0] == 0x43 &&  /* C */ relay_rxlen == 9)
                    break;                /* again, with the cookie */
                if (relay_rx[0] == want)
                    return 0;
            }
            relay_tick();
        }
    }
    return 1;
}

unsigned char relay_hello(void)
{
    relay_tx[0] = 0x48;                      /* H */
    relay_tx[1] = RELAY_VERSION;
    memcpy(relay_tx + 2, relay_game, 4);
    memcpy(relay_tx + 6, relay_name, 8);
    memcpy(relay_tx + 14, relay_group, 4);
    memcpy(relay_tx + 18, relay_token, 8);
    relay_tx[26] = RELAY_INPUT;              /* the input size (version 5) */
    memcpy(relay_tx + 27, relay_cookie, 8);
    return 35;
}

unsigned char relay_input(unsigned int next, const unsigned char *in, unsigned int sumstep, unsigned int sum)
{
    unsigned char *t = relay_tx + 3 + RELAY_INPUT;
    relay_tx[0] = 0x49;                      /* I */
    relay_tx[1] = next & 0xFF;
    relay_tx[2] = next >> 8;
    memcpy(relay_tx + 3, in, RELAY_INPUT);
    t[0] = sumstep & 0xFF;
    t[1] = sumstep >> 8;
    t[2] = sum & 0xFF;
    t[3] = sum >> 8;
    return 7 + RELAY_INPUT;
}

unsigned char relay_size_ok(void)
{
    return relay_rxlen == 42 && relay_rx[41] == RELAY_INPUT;    /* START ends with the size */
}

unsigned char relay_result(unsigned int step, unsigned char winner,
                           const unsigned char score[4], const unsigned char other[4])
{
    relay_tx[0] = 0x46;                      /* F */
    relay_tx[1] = step & 0xFF;
    relay_tx[2] = step >> 8;
    relay_tx[3] = winner;
    memcpy(relay_tx + 4, score, 4);
    memcpy(relay_tx + 8, other, 4);
    return 12;
}

unsigned char relay_bye(void)
{
    relay_tx[0] = 0x42;                      /* B */
    return 1;
}

unsigned char relay_register(void)
{
    relay_tx[0] = 0x4E;                      /* N */
    memcpy(relay_tx + 1, relay_name, 8);
    memcpy(relay_tx + 9, relay_cookie, 8);
    return 17;
}

unsigned char relay_query(unsigned char page)
{
    relay_tx[0] = 0x51;                      /* Q */
    memcpy(relay_tx + 1, relay_game, 4);
    relay_tx[5] = page;
    memcpy(relay_tx + 6, relay_name, 8);
    memcpy(relay_tx + 14, relay_cookie, 8);
    return 22;
}
