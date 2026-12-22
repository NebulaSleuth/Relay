#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The logos of the operator's own games (logos/ARNA.png, logos/RACR.png),
made from the games' own art: Arena's ship sprite and X-Racer's car, each
with the title as the game's own menu draws it. Needs Pillow and the Arena
and X-Racer repos beside this one (or --arena / --racer).

    python tools/make_logos.py [--arena ../Arena] [--racer ../X-Racer]

The PNGs are committed; run this only to change them.
"""
import argparse
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent.parent
W, H = 384, 128                         # the logo, as a web page shows it at most

# C64 colours (the "Pepto" palette)
BLACK, WHITE, CYAN, PURPLE = (0, 0, 0), (255, 255, 255), (112, 164, 178), (111, 61, 134)
BLUE, YELLOW, ORANGE, BROWN = (53, 40, 121), (184, 199, 111), (111, 79, 37), (67, 57, 0)
LRED, DGREY, GREY, LGREEN = (154, 103, 89), (68, 68, 68), (108, 108, 108), (154, 210, 132)
LBLUE, LGREY, RED = (108, 94, 181), (149, 149, 149), (104, 55, 43)
# Arena's menu logo: white, yellow, orange, red as its VIC-X version shows them
ARENA_WHITE, ARENA_YELLOW, ARENA_ORANGE, ARENA_RED = (255, 255, 255), (255, 255, 70), (183, 99, 30), (175, 60, 88)

FONT = {                                # 5 x 7, "#" set
    "A": [".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"],
    "C": [".###.", "#...#", "#....", "#....", "#....", "#...#", ".###."],
    "E": ["#####", "#....", "#....", "####.", "#....", "#....", "#####"],
    "N": ["#...#", "##..#", "#.#.#", "#.#.#", "#..##", "#...#", "#...#"],
    "R": ["####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"],
    "X": ["#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"],
    "-": [".....", ".....", ".....", ".###.", ".....", ".....", "....."],
    "L": ["#....", "#....", "#....", "#....", "#....", "#....", "#####"],
    "Y": ["#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."],
    "6": ["..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."],
    "4": ["...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."],
    " ": [".....", ".....", ".....", ".....", ".....", ".....", "....."],
}


def text(img, s, x, y, scale, rows, shadow):
    """s in FONT at (x, y), each pixel scale x scale; rows: a colour per font
    row (the raster bars of a C64 logo); shadow drawn one pixel down-right."""
    for dx, dy, solid in ((scale // 2, scale // 2, shadow), (0, 0, None)):
        cx = x
        for ch in s:
            for r, line in enumerate(FONT[ch]):
                for c, bit in enumerate(line):
                    if bit == "#":
                        col = solid or rows[r]
                        for py in range(scale):
                            for px in range(scale):
                                img.putpixel((cx + c * scale + px + dx, y + r * scale + py + dy), col)
            cx += 6 * scale


def width(s, scale):
    return len(s) * 6 * scale - scale


def stars(img, seed, colours, n):
    import random
    rnd = random.Random(seed)
    for _ in range(n):
        x, y = rnd.randrange(img.width // 2) * 2, rnd.randrange(img.height // 2) * 2
        c = rnd.choice(colours)
        for p in ((x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)):
            img.putpixel(p, c)


def arena(repo):
    img = Image.new("RGB", (W, H), BLACK)
    stars(img, 64, (DGREY, GREY, LBLUE), 60)
    for x in range(W):                  # a floor line, as the arena's edge
        for y in (H - 10, H - 9):
            img.putpixel((x, y), BLUE)
    sheet = Image.open(repo / "src/art/arena_ship.png").convert("RGBA")
    ship = sheet.crop((0, 0, 32, 32)).resize((96, 96), Image.NEAREST)
    img.paste(ship, (12, (H - 96) // 2 - 4), ship)
    # the title as the game draws it: its menu's logo (src/menu_art.py's LOGO,
    # blocks of 4 x 4 pixels there) and that logo's colours, which go by the
    # menu's text rows: the first row of blocks white, then two each yellow,
    # orange and red (as the VIC-X version shows them)
    import sys
    sys.path.insert(0, str(repo / "src"))
    import menu_art
    title, scale = menu_art.LOGO, 7
    rows = [ARENA_WHITE] + [ARENA_YELLOW] * 2 + [ARENA_ORANGE] * 2 + [ARENA_RED] * 2
    assert len(title) == len(rows)
    x0 = 124 + (W - 124 - scale * len(title[0])) // 2 - 6
    y0 = (H - scale * len(title)) // 2 - 4
    for r, line in enumerate(title):
        for c, bit in enumerate(line):
            if bit == "#":
                img.paste(rows[r], (x0 + c * scale, y0 + r * scale, x0 + (c + 1) * scale, y0 + (r + 1) * scale))
    return img


def racer(repo):
    img = Image.new("RGB", (W, H), BLACK)
    for y in range(H - 24, H):          # the road, with a checkered edge
        for x in range(W):
            img.putpixel((x, y), DGREY if y > H - 20 else GREY)
    for x in range(0, W, 8):
        for y in range(H - 24, H - 20):
            img.putpixel((x + (4 if (y // 4) % 2 else 0), y), WHITE)
            for k in range(1, 4):
                if x + k + 4 < W:
                    img.putpixel((x + k + (4 if (y // 4) % 2 else 0), y), WHITE)
    for x in range(0, W, 32):           # lane marks
        for k in range(16):
            if x + k < W:
                img.putpixel((x + k, H - 11), YELLOW)
                img.putpixel((x + k, H - 10), YELLOW)
    car = Image.open(repo / "src/art/racer_spin/view_2.png").convert("RGB")
    key = car.getpixel((0, 0))           # (the magenta backdrop)
    car = car.resize((car.width // 4, car.height // 4), Image.NEAREST)
    mask = Image.eval(car.convert("L"), lambda v: 255)
    px, mp = car.load(), mask.load()
    for y in range(car.height):
        for x in range(car.width):
            r, g, b = px[x, y]
            if abs(r - key[0]) < 60 and abs(g - key[1]) < 60 and abs(b - key[2]) < 60:
                mp[x, y] = 0
    img.paste(car, (W - car.width - 6, H - car.height - 12), mask)
    # the title as the game draws it (its menu's logo, tools/gen_racer.py's
    # logo(), in the colours of the player's teal car bank), at twice its size
    import sys
    sys.path.insert(0, str(repo / "tools"))
    import gen_racer as G
    pal = G.car_bank(G.CAR_BODY[7])
    title = G.logo()
    for y, row in enumerate(title):
        for x, v in enumerate(row):
            if v:
                for dy in (0, 1):
                    for dx in (0, 1):
                        img.putpixel(((W - 2 * len(row)) // 2 + 2 * x + dx, 4 + 2 * y + dy), pal[v - 1])
    return img


def dume(repo):
    """Dume's logo: the top of its menu picture (src/art/dume-title.png,
    1200 x 896), where the logo is, at the site's 3:1."""
    im = Image.open(repo / "src/art/dume-title.png").convert("RGB")
    top = round(im.width / 3)
    return im.crop((0, 15, im.width, 15 + top)).resize((W, H), Image.LANCZOS)


SITE_FONT = {                           # 7 x 7, the owner's design (2026-12-17)
    "C": [".####..", "##..##.", "##.....", "##.....", "##.....", "##..##.", ".####.."],
    "6": [".####..", "##..##.", "##.....", "#####..", "##..##.", "##..##.", ".####.."],
    "4": ["....##.", "...###.", "..####.", "##..##.", "#######", "....##.", "....##."],
    "R": ["#####..", "##..##.", "##..##.", "#####..", "####...", "##.##..", "##..##."],
    "E": ["######.", "##.....", "##.....", "####...", "##.....", "##.....", "######."],
    "L": ["##.....", "##.....", "##.....", "##.....", "##.....", "##.....", "######."],
    "A": ["..##...", ".####..", "##..##.", "######.", "##..##.", "##..##.", "##..##."],
    "Y": ["##..##.", "##..##.", "##..##.", ".####..", "..##...", "..##...", "..##..."],
}
SITE_NAVY, SITE_WHITE = (29, 28, 102), (255, 255, 255)
SITE_BANDS = [(250, 212, 64)] * 3 + [(240, 138, 60)] * 2 + [(214, 64, 52)] * 2   # RELAY's rows


def site(unit=3):
    """The web pages' title, as the owner drew it: C64 in white over RELAY
    in yellow, orange and red bands, on navy; each font pixel unit x unit."""
    w, h = 43 * unit, 19 * unit                     # 2 border, 5 letters of 8, 7 + 1 + 7 rows, 2 border
    img = Image.new("RGB", (w, h), SITE_NAVY)

    def line(s, y0, colour):
        for k, ch in enumerate(s):
            for r, row in enumerate(SITE_FONT[ch]):
                for c, bit in enumerate(row):
                    if bit == "#":
                        x, y = (2 + 8 * k + c) * unit, (y0 + r) * unit
                        img.paste(colour(r), (x, y, x + unit, y + unit))
    line("C64", 2, lambda r: SITE_WHITE)
    line("RELAY", 10, lambda r: SITE_BANDS[r])
    return img


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--arena", type=Path, default=HERE.parent / "Arena")
    ap.add_argument("--racer", type=Path, default=HERE.parent / "X-Racer")
    ap.add_argument("--dume", type=Path, default=HERE.parent / "Dume")
    a = ap.parse_args()
    out = HERE / "logos"
    out.mkdir(exist_ok=True)
    for code, img in (("ARNA", arena(a.arena)), ("RACR", racer(a.racer)), ("DUME", dume(a.dume)),
                      ("relay", site())):
        img.save(out / f"{code}.png", optimize=True)
        print(out / f"{code}.png", (out / f"{code}.png").stat().st_size, "bytes")


if __name__ == "__main__":
    main()
