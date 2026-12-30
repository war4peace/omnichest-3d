/* The points and triangles of a .3mf's mesh, read from its text as it is
 * unpacked. rendering/threemf_text.py loads this library, and
 * scripts/build-readers.sh builds it.
 *
 * A .3mf keeps its mesh as XML, one element for each point and triangle, and
 * they are nearly all of the text. This reads what stands inside <vertices>
 * and <triangles>, and hands everything else on, as the skeleton, to Python's
 * XML parser. The skeleton is the file with those two elements emptied, so
 * the objects, the parts and the build are read by the same code as ever.
 *
 * It takes only what it knows: <vertex/> and <triangle/>, or either with its
 * closing tag, with plain numbers and ASCII in their attributes. For anything else it answers UNKNOWN, and
 * the caller reads the file again without it. So it never has to guess, and
 * never decides that a file is broken.
 *
 * The text in hand ends with a 0, and a text with a 0 inside is UNKNOWN. The
 * loops below stop at that 0 because it is no digit, no space and no letter,
 * and then ask for more text.
 */

#define _GNU_SOURCE
#include <locale.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

enum { OK = 0, UNKNOWN = 1, NO_MEMORY = 2, MORE = 3 };
enum { OUTSIDE = 0, VERTICES = 1, TRIANGLES = 2 };

/* An element that is still not whole after this much text is none we know. */
#define MOST_WAITING ((size_t)64 << 20)
/* More steps than this to a paint code's place, and the codes were made to
 * collide. */
#define MOST_STEPS 4096

typedef struct {
    char *at;
    size_t size, room;
} bytes;

typedef struct {
    int kind;
    size_t count, room;
    double *points;    /* three for each vertex */
    int64_t *corners;  /* three for each triangle */
    size_t painted_count, painted_room;
    int64_t *painted;  /* the triangles with a paint code */
    int64_t *codes;    /* and the number of each one's code */
} run;

typedef struct {
    int mode, status;
    bytes text;      /* what is not read yet, and a 0 */
    bytes skeleton;  /* what the last feed handed on */
    run *runs;
    size_t run_count, run_room;
    bytes code_text;    /* every paint code once, one after another */
    uint64_t *code_end; /* where each one ends in it */
    size_t code_count, code_room;
    uint64_t *slots;    /* the codes by their hash: number and 1 more */
    size_t slot_count;
    locale_t plain;
} scan;

/* A run as Python takes it, field for field. */
typedef struct {
    int64_t kind;
    int64_t count;
    int64_t painted_count;
    void *numbers;
    void *painted;
    void *codes;
} taken;

/* Room for `more` elements of `width` bytes after `count`, or 0. */
static int make_room(void **at, size_t *room, size_t count, size_t more, size_t width)
{
    if (more <= *room - count)
        return 1;
    size_t wanted = *room ? *room * 2 : 1024;
    while (wanted - count < more)
        wanted *= 2;
    if (wanted > SIZE_MAX / 2 / width)
        return 0;
    void *moved = realloc(*at, wanted * width);
    if (!moved)
        return 0;
    *at = moved;
    *room = wanted;
    return 1;
}

static int append(bytes *to, const char *from, size_t size)
{
    if (!make_room((void **)&to->at, &to->room, to->size, size, 1))
        return NO_MEMORY;
    memcpy(to->at + to->size, from, size);
    to->size += size;
    return OK;
}

static inline int is_space(char c) { return c == ' ' || c == '\n' || c == '\t' || c == '\r'; }
static inline int is_digit(char c) { return c >= '0' && c <= '9'; }

static inline int is_name(char c)
{
    char low = c | 0x20;
    return (low >= 'a' && low <= 'z') || is_digit(c) || c == '_' || c == ':' || c == '-' || c == '.';
}

static inline int is_letter(char c) { return ((c | 0x20) >= 'a' && (c | 0x20) <= 'z') || c == '_'; }

/* Whether characters of a name make one: a letter first, and again after the
 * colon of a prefix. */
static int is_whole_name(const char *name, size_t size)
{
    if (!size || !is_letter(*name))
        return 0;
    const char *colon = memchr(name, ':', size);
    if (!colon)
        return 1;
    size_t rest = size - (size_t)(colon + 1 - name);
    return rest && is_letter(colon[1]) && !memchr(colon + 1, ':', rest);
}

/* What may stand in a value that is kept or skipped unread: a character that
 * XML leaves as it is, and that ends no value. */
static inline int is_plain(char c) { return c >= ' ' && c < 0x7f && c != '<' && c != '&'; }

/* Whether a name, its prefix left out, is `wanted`. */
static int is_called(const char *name, size_t size, const char *wanted)
{
    const char *colon = memrchr(name, ':', size);
    if (colon) {
        size -= (size_t)(colon + 1 - name);
        name = colon + 1;
    }
    return size == strlen(wanted) && memcmp(name, wanted, size) == 0;
}

static const double TENS[] = {1e0,  1e1,  1e2,  1e3,  1e4,  1e5,  1e6,  1e7,  1e8,  1e9,  1e10, 1e11,
                              1e12, 1e13, 1e14, 1e15, 1e16, 1e17, 1e18, 1e19, 1e20, 1e21, 1e22};

/* A number up to its closing quote, as Python's float() reads it: the double
 * nearest to it. Fifteen digits and a small power of ten are both exact as
 * doubles, so one division gives that; the rest is strtod's. */
static int read_number(scan *s, const char **at, char quote, double *into)
{
    const char *start = *at, *p = start;
    int negative = *p == '-';
    if (*p == '-' || *p == '+')
        p++;
    uint64_t digits = 0;
    int counted = 0, any = 0, after = 0, power = 0;
    for (; is_digit(*p); p++) {
        any = 1;
        if (counted || *p != '0')
            counted++;
        if (counted <= 18)
            digits = digits * 10 + (uint64_t)(*p - '0');
    }
    if (*p == '.') {
        p++;
        for (; is_digit(*p); p++) {
            any = 1;
            after++;
            if (counted || *p != '0')
                counted++;
            if (counted <= 18)
                digits = digits * 10 + (uint64_t)(*p - '0');
        }
    }
    if (any && (*p == 'e' || *p == 'E')) {
        p++;
        int down = *p == '-', size = 0;
        if (*p == '-' || *p == '+')
            p++;
        for (; is_digit(*p) && size < 6; p++, size++)
            power = power * 10 + (*p - '0');
        if (*p && !size)
            return UNKNOWN;
        if (down)
            power = -power;
    }
    if (!*p)
        return MORE;
    if (*p != quote || !any)
        return UNKNOWN;
    *at = p;
    power -= after;
    if (counted <= 18 && digits <= ((uint64_t)1 << 53) && power >= -22 && power <= 22) {
        double value = (double)digits;
        value = power < 0 ? value / TENS[-power] : value * TENS[power];
        *into = negative ? -value : value;
        return OK;
    }
    char copy[64];
    size_t size = (size_t)(p - start);
    if (size >= sizeof copy)
        return UNKNOWN;
    memcpy(copy, start, size);
    copy[size] = 0;
    char *end;
    *into = strtod_l(copy, &end, s->plain);
    return end == copy + size ? OK : UNKNOWN;
}

static int read_index(const char **at, char quote, int64_t *into)
{
    const char *p = *at;
    int negative = *p == '-';
    if (negative)
        p++;
    const char *first = p;
    int64_t value = 0;
    for (; is_digit(*p) && p - first < 18; p++)
        value = value * 10 + (*p - '0');
    if (!*p)
        return MORE;
    if (*p != quote || p == first)
        return UNKNOWN;
    *at = p;
    *into = negative ? -value : value;
    return OK;
}

static int skip_value(const char **at, char quote)
{
    const char *p = *at;
    while (*p != quote) {
        if (!is_plain(*p))
            return *p ? UNKNOWN : MORE;
        p++;
    }
    *at = p;
    return OK;
}

static uint64_t hash_of(const char *text, size_t size)
{
    uint64_t hash = 0x9e3779b97f4a7c15u ^ size, word;
    for (; size >= 8; text += 8, size -= 8) {
        memcpy(&word, text, 8);
        hash = (hash ^ word) * 0xff51afd7ed558ccdu;
        hash ^= hash >> 32;
    }
    word = 0;
    memcpy(&word, text, size);
    hash = (hash ^ word) * 0xff51afd7ed558ccdu;
    return hash ^ hash >> 29;
}

static const char *code_at(const scan *s, uint64_t number, size_t *size)
{
    uint64_t start = number ? s->code_end[number - 1] : 0;
    *size = (size_t)(s->code_end[number] - start);
    return s->code_text.at + start;
}

/* The number of a paint code, counted as each is first met. A painted model
 * holds millions of painted triangles and a few thousand codes. */
static int number_of(scan *s, const char *code, size_t size, int64_t *into)
{
    if (s->code_count * 2 >= s->slot_count) {
        size_t wanted = s->slot_count ? s->slot_count * 2 : 1024;
        uint64_t *slots = calloc(wanted, sizeof *slots);
        if (!slots)
            return NO_MEMORY;
        for (uint64_t number = 0; number < s->code_count; number++) {
            size_t length;
            const char *text = code_at(s, number, &length);
            size_t slot = hash_of(text, length) & (wanted - 1);
            while (slots[slot])
                slot = (slot + 1) & (wanted - 1);
            slots[slot] = number + 1;
        }
        free(s->slots);
        s->slots = slots;
        s->slot_count = wanted;
    }
    size_t slot = hash_of(code, size) & (s->slot_count - 1);
    for (int steps = 0; s->slots[slot]; slot = (slot + 1) & (s->slot_count - 1)) {
        size_t length;
        const char *text = code_at(s, s->slots[slot] - 1, &length);
        if (length == size && memcmp(text, code, size) == 0) {
            *into = (int64_t)(s->slots[slot] - 1);
            return OK;
        }
        if (++steps > MOST_STEPS)
            return UNKNOWN;
    }
    if (append(&s->code_text, code, size) != OK ||
        !make_room((void **)&s->code_end, &s->code_room, s->code_count, 1, sizeof *s->code_end))
        return NO_MEMORY;
    s->code_end[s->code_count] = s->code_text.size;
    s->slots[slot] = ++s->code_count;
    *into = (int64_t)(s->code_count - 1);
    return OK;
}

static int add_paint(scan *s, run *to, const char *code, size_t size)
{
    int64_t number;
    int status = number_of(s, code, size, &number);
    if (status != OK)
        return status;
    if (to->painted_count == to->painted_room) {
        size_t room = to->painted_room;
        if (!make_room((void **)&to->painted, &room, to->painted_count, 1, sizeof *to->painted) ||
            !make_room((void **)&to->codes, &to->painted_room, to->painted_count, 1, sizeof *to->codes))
            return NO_MEMORY;
    }
    to->painted[to->painted_count] = (int64_t)to->count;
    to->codes[to->painted_count++] = number;
    return OK;
}

/* The closing tag of an element that holds nothing, after its '>'. */
static int read_closing(const char **at, const char *name, size_t size)
{
    const char *p = *at;
    while (is_space(*p))
        p++;
    for (size_t i = 0; i < size + 3; i++, p++) {
        char wanted = i == 0 ? '<' : i == 1 ? '/' : i == size + 2 ? '>' : name[i - 2];
        if (*p != wanted)
            return *p ? UNKNOWN : MORE;
    }
    *at = p;
    return OK;
}

/* One <vertex/> or <triangle/>, which begins at *at. */
static int read_element(scan *s, run *to, const char **at)
{
    int points = to->kind == VERTICES;
    const char *p = *at + 1, *name = p, *element = p;
    double point[3] = {0, 0, 0};
    int64_t corner[3] = {0, 0, 0};
    unsigned seen = 0;
    /* PrusaSlicer's code has a prefix, and Bambu Studio's has none and wins. */
    const char *paint[2] = {0, 0};
    size_t paint_size[2] = {0, 0};
    int status;

    while (is_name(*p))
        p++;
    if (!*p)
        return MORE;
    size_t element_size = (size_t)(p - element);
    if (!is_whole_name(element, element_size) || !is_called(element, element_size, points ? "vertex" : "triangle"))
        return UNKNOWN;
    for (;;) {
        int spaced = is_space(*p);
        while (is_space(*p))
            p++;
        if (*p == '/') {
            if (!p[1])
                return MORE;
            if (p[1] != '>')
                return UNKNOWN;
            p += 2;
            break;
        }
        if (*p == '>') {
            p++;
            if ((status = read_closing(&p, element, element_size)) != OK)
                return status;
            break;
        }
        if (!*p)
            return MORE;
        if (!spaced)
            return UNKNOWN;
        name = p;
        while (is_name(*p))
            p++;
        size_t size = (size_t)(p - name);
        while (is_space(*p))
            p++;
        if (!*p)
            return MORE;
        if (*p != '=' || !is_whole_name(name, size))
            return UNKNOWN;
        p++;
        while (is_space(*p))
            p++;
        char quote = *p;
        if (!quote)
            return MORE;
        if (quote != '"' && quote != '\'')
            return UNKNOWN;
        const char *value = ++p;
        int axis = -1, code = -1;
        if (points) {
            if (size == 1 && *name >= 'x' && *name <= 'z')
                axis = *name - 'x';
        } else if (size == 2 && *name == 'v' && name[1] >= '1' && name[1] <= '3') {
            axis = name[1] - '1';
        } else if (size == 11 && memcmp(name, "paint_color", 11) == 0) {
            code = 0;
        } else if (is_called(name, size, "mmu_segmentation")) {
            code = 1;
        }
        if (axis >= 0) {
            if (seen & 1u << axis)
                return UNKNOWN;
            seen |= 1u << axis;
            status = points ? read_number(s, &p, quote, &point[axis]) : read_index(&p, quote, &corner[axis]);
        } else {
            status = skip_value(&p, quote);
        }
        if (status != OK)
            return status;
        if (code >= 0) {
            if (paint[code])
                return UNKNOWN;
            paint[code] = value;
            paint_size[code] = (size_t)(p - value);
        }
        p++;
    }
    if (!points && seen != 7)
        return UNKNOWN;
    if (!make_room(points ? (void **)&to->points : (void **)&to->corners, &to->room, to->count, 1, 24))
        return NO_MEMORY;
    if (points) {
        memcpy(to->points + 3 * to->count, point, sizeof point);
    } else {
        memcpy(to->corners + 3 * to->count, corner, sizeof corner);
        int which = paint_size[0] ? 0 : 1;
        if (paint_size[which] && (status = add_paint(s, to, paint[which], paint_size[which])) != OK)
            return status;
    }
    to->count++;
    *at = p;
    return OK;
}

/* What stands inside <vertices> or <triangles>, up to the closing tag, which
 * goes to the skeleton. */
static int read_inside(scan *s, const char **at)
{
    run *to = &s->runs[s->run_count - 1];
    for (;;) {
        const char *p = *at;
        while (is_space(*p))
            p++;
        *at = p;
        if (!*p)
            return MORE;
        if (*p != '<')
            return UNKNOWN;
        if (p[1] != '/') {
            int status = p[1] ? read_element(s, to, at) : MORE;
            if (status != OK)
                return status;
            continue;
        }
        const char *name = p + 2, *after = name;
        while (is_name(*after))
            after++;
        if (!*after)
            return MORE;
        if (*after != '>' ||
            !is_called(name, (size_t)(after - name), to->kind == VERTICES ? "vertices" : "triangles"))
            return UNKNOWN;
        *at = after + 1;
        s->mode = OUTSIDE;
        return append(&s->skeleton, p, (size_t)(after + 1 - p));
    }
}

static int begin_run(scan *s, int kind)
{
    if (!make_room((void **)&s->runs, &s->run_room, s->run_count, 1, sizeof *s->runs))
        return NO_MEMORY;
    memset(&s->runs[s->run_count], 0, sizeof *s->runs);
    s->runs[s->run_count++].kind = kind;
    return OK;
}

/* One tag, comment or stretch of text outside of them, for the skeleton. */
static int read_outside(scan *s, const char **at, const char *end)
{
    const char *p = *at, *after;
    size_t size = (size_t)(end - p);
    if (*p != '<') {
        after = memchr(p, '<', size);
        if (!after)
            after = end;
        *at = after;
        return append(&s->skeleton, p, (size_t)(after - p));
    }
    if (size < 2)
        return MORE;
    if (p[1] == '!' || p[1] == '?') {
        const char *closing;
        size_t opened;
        if (p[1] == '?') {
            closing = "?>";
            opened = 2;
        } else if (size >= 4 && memcmp(p, "<!--", 4) == 0) {
            closing = "-->";
            opened = 4;
        } else if (size >= 9 && memcmp(p, "<![CDATA[", 9) == 0) {
            closing = "]]>";
            opened = 9;
        } else {
            return size < 9 ? MORE : UNKNOWN; /* a DOCTYPE */
        }
        after = memmem(p + opened, size - opened, closing, strlen(closing));
        if (!after)
            return MORE;
        after += strlen(closing);
        *at = after;
        return append(&s->skeleton, p, (size_t)(after - p));
    }
    char quote = 0;
    for (after = p + 1; quote || *after != '>'; after++) {
        if (!*after)
            return MORE;
        if (quote ? *after == quote : *after == '"' || *after == '\'')
            quote = quote ? 0 : *after;
    }
    after++;
    *at = after;
    int status = append(&s->skeleton, p, (size_t)(after - p));
    if (status != OK || p[1] == '/')
        return status;
    const char *name = p + 1, *past = name;
    while (is_name(*past))
        past++;
    size_t length = (size_t)(past - name);
    int kind = is_called(name, length, "vertices") ? VERTICES : is_called(name, length, "triangles") ? TRIANGLES : 0;
    if (!kind)
        return OK;
    if (after[-2] != '/')
        s->mode = kind;
    return begin_run(s, kind);
}

scan *omnichest_3mf_new(void)
{
    scan *s = calloc(1, sizeof *s);
    if (!s)
        return 0;
    s->plain = newlocale(LC_ALL_MASK, "C", (locale_t)0);
    if (!s->plain) {
        free(s);
        return 0;
    }
    return s;
}

/* Reads `size` more bytes of the text; `last` for the end of it. OK, UNKNOWN
 * or NO_MEMORY, and after one of the last two it stays that. */
int omnichest_3mf_feed(scan *s, const char *data, size_t size, int last)
{
    if (s->status != OK)
        return s->status;
    s->skeleton.size = 0;
    /* UTF-16 begins with one of these two, or has a 0 in its first letters. */
    if (size && (memchr(data, 0, size) || (unsigned char)data[0] >= 0xfe))
        return s->status = UNKNOWN;
    if (!make_room((void **)&s->text.at, &s->text.room, s->text.size, size + 1, 1))
        return s->status = NO_MEMORY;
    if (size)
        memcpy(s->text.at + s->text.size, data, size);
    s->text.size += size;
    s->text.at[s->text.size] = 0;
    const char *p = s->text.at, *end = p + s->text.size;
    int status = OK;
    while (status == OK && p < end)
        status = s->mode == OUTSIDE ? read_outside(s, &p, end) : read_inside(s, &p);
    size_t left = (size_t)(end - p);
    if (status == MORE)
        status = last || left > MOST_WAITING ? UNKNOWN : OK;
    if (last && s->mode != OUTSIDE)
        status = UNKNOWN;
    memmove(s->text.at, p, left);
    s->text.size = left;
    return s->status = status;
}

const char *omnichest_3mf_skeleton(const scan *s, size_t *size)
{
    *size = s->skeleton.size;
    return s->skeleton.at;
}

size_t omnichest_3mf_runs(const scan *s) { return s->run_count; }

/* Gives run `number` to the caller, who frees its three arrays with
 * omnichest_3mf_release. Nothing for a run that is not whole. */
int omnichest_3mf_take(scan *s, size_t number, taken *into)
{
    memset(into, 0, sizeof *into);
    if (number >= s->run_count || (number == s->run_count - 1 && s->mode != OUTSIDE))
        return UNKNOWN;
    run *from = &s->runs[number];
    into->kind = from->kind;
    into->count = (int64_t)from->count;
    into->painted_count = (int64_t)from->painted_count;
    into->numbers = from->kind == VERTICES ? (void *)from->points : (void *)from->corners;
    into->painted = from->painted;
    into->codes = from->codes;
    int kind = from->kind;
    memset(from, 0, sizeof *from);
    from->kind = kind;
    return OK;
}

/* The paint codes: their number, their text and where each ends in it. */
size_t omnichest_3mf_codes(const scan *s, const char **text, const uint64_t **ends)
{
    *text = s->code_text.at;
    *ends = s->code_end;
    return s->code_count;
}

void omnichest_3mf_release(void *array) { free(array); }

void omnichest_3mf_free(scan *s)
{
    if (!s)
        return;
    for (size_t i = 0; i < s->run_count; i++) {
        free(s->runs[i].points);
        free(s->runs[i].corners);
        free(s->runs[i].painted);
        free(s->runs[i].codes);
    }
    free(s->runs);
    free(s->text.at);
    free(s->skeleton.at);
    free(s->code_text.at);
    free(s->code_end);
    free(s->slots);
    freelocale(s->plain);
    free(s);
}
