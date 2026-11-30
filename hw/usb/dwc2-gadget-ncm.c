/*
 * DWC2 device mode: the built-in host's CDC-NCM side
 *
 * With gadget-netdev set (a -netdev, e.g. user with hostfwd), the built-in
 * host of dwc2-gadget.c also drives a CDC-NCM function it finds in the
 * gadget's configuration, as a computer's NCM driver does: it selects the
 * data interface's alternate setting 1 at enumeration (the gadget reports
 * its link up), drains the notification endpoint, and carries NTB16 blocks
 * on the bulk pair. Ethernet frames from the netdev go to the gadget, one
 * datagram per OUT block; every datagram of an IN block goes to the netdev.
 *
 * Without gadget-netdev the function is enumerated but its data interface
 * stays at alt 0: a computer with no NCM driver.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qemu/log.h"
#include "hw/usb/hcd-dwc2.h"
#include "hw/usb/dwc2-gadget.h"
#include "net/net.h"

#define NTH16_SIG       0x484d434eu     /* "NCMH" */
#define NDP16_SIG       0x304d434eu     /* "NCM0" */
#define NCM_QMAX        256             /* frames waiting for the gadget */
#define NCM_FRAME_MAX   1514

bool dwc2_ncm_wanted(DWC2Gadget *g)
{
    return g->ncm_nic != NULL && g->ncm_iface >= 0 && g->ncm_in > 0 &&
           g->ncm_out > 0;
}

void dwc2_ncm_parse_reset(DWC2Gadget *g)
{
    g->ncm_iface = -1;
    g->ncm_in = g->ncm_out = g->ncm_notify = -1;
}

/* one descriptor of the configuration, after the interface it belongs to */
void dwc2_ncm_parse_desc(DWC2Gadget *g, const uint8_t *p, int ifn, int alt,
                         int cls, int sub, int proto)
{
    if (p[1] != 5 || p[0] < 7) {
        return;
    }
    if (cls == 2 && sub == 0x0d && (p[3] & 3) == 3 && (p[2] & 0x80)) {
        g->ncm_notify = p[2] & 0xf;             /* NCM communication IF */
    } else if (cls == 0x0a && proto == 1 && alt == 1 && (p[3] & 3) == 2) {
        g->ncm_iface = ifn;                     /* NCM data IF, alt 1 */
        if (p[2] & 0x80) {
            g->ncm_in = p[2] & 0xf;
        } else {
            g->ncm_out = p[2] & 0xf;
        }
    }
}

static void ncm_drop_queue(DWC2Gadget *g)
{
    GByteArray *f;

    while ((f = g_queue_pop_head(g->ncm_q))) {
        g_byte_array_unref(f);
    }
}

void dwc2_ncm_link_down(DWC2Gadget *g)
{
    dwc2_ncm_parse_reset(g);
    g->ncm_up = false;
    if (g->ncm_q) {
        ncm_drop_queue(g);
    }
}

/* the data interface's alt 1 has been selected: the link is up */
void dwc2_ncm_set_up(DWC2Gadget *g)
{
    g->ncm_up = true;
    g->ncm_ups++;
    ncm_drop_queue(g);
}

/* an IN block from the gadget: each datagram to the netdev */
static void ncm_in_block(DWC2Gadget *g, const uint8_t *b, unsigned n)
{
    unsigned blen, ndp, hops = 0;

    if (n < 12 || ldl_le_p(b) != NTH16_SIG || lduw_le_p(b + 4) != 12) {
        g->ncm_bad++;
        return;
    }
    blen = lduw_le_p(b + 8);
    ndp = lduw_le_p(b + 10);
    if (blen > n) {
        g->ncm_bad++;
        return;
    }
    while (ndp && hops++ < 4) {
        unsigned len, i;

        if (ndp + 8 > blen || ldl_le_p(b + ndp) != NDP16_SIG) {
            g->ncm_bad++;
            return;
        }
        len = lduw_le_p(b + ndp + 4);
        if (len < 16 || ndp + len > blen) {
            g->ncm_bad++;
            return;
        }
        for (i = ndp + 8; i + 4 <= ndp + len; i += 4) {
            unsigned at = lduw_le_p(b + i), fl = lduw_le_p(b + i + 2);

            if (!at || !fl) {
                break;
            }
            if (at + fl > blen || fl > NCM_FRAME_MAX) {
                g->ncm_bad++;
                continue;
            }
            qemu_send_packet(qemu_get_queue(g->ncm_nic), b + at, fl);
            g->ncm_to_net++;
        }
        ndp = lduw_le_p(b + ndp + 6);
    }
}

/* one frame as an OUT block: NTH16, the datagram at 12, the NDP16 after */
static unsigned ncm_out_block(DWC2Gadget *g, const uint8_t *f, unsigned fl,
                              uint8_t *b)
{
    unsigned ndp = (12 + fl + 3) & ~3u, total = ndp + 16;

    memset(b, 0, total);
    stl_le_p(b, NTH16_SIG);
    stw_le_p(b + 4, 12);
    stw_le_p(b + 6, g->ncm_seq++);
    stw_le_p(b + 8, total);
    stw_le_p(b + 10, ndp);
    memcpy(b + 12, f, fl);
    stl_le_p(b + ndp, NDP16_SIG);
    stw_le_p(b + ndp + 4, 16);
    stw_le_p(b + ndp + 6, 0);
    stw_le_p(b + ndp + 8, 12);
    stw_le_p(b + ndp + 10, fl);
    return total;                               /* the 0/0 end: memset */
}

/* the run phase, once a microframe */
void dwc2_ncm_poll(DWC2State *s)
{
    DWC2Gadget *g = &s->gadget;
    static uint8_t buf[16384 + 64];
    int n;

    if (!g->ncm_up) {
        return;
    }
    if (g->ncm_notify > 0 && dwc2_gadget_in_armed(s, g->ncm_notify)) {
        if (dwc2_gadget_ep_in(s, g->ncm_notify, buf, 64) > 0) {
            g->ncm_notes++;
        }
    }
    if (dwc2_gadget_in_armed(s, g->ncm_in)) {
        n = dwc2_gadget_ep_in(s, g->ncm_in, buf, sizeof(buf));
        if (n > 0) {
            g->ncm_in_blocks++;
            ncm_in_block(g, buf, n);
        }
    }
    if (!g_queue_is_empty(g->ncm_q) &&
        dwc2_gadget_out_room(s, g->ncm_out) >= 12 + NCM_FRAME_MAX + 20) {
        GByteArray *f = g_queue_pop_head(g->ncm_q);
        unsigned t = ncm_out_block(g, f->data, f->len, buf);

        dwc2_gadget_ep_out(s, g->ncm_out, buf, t);
        g->ncm_out_blocks++;
        g_byte_array_unref(f);
        qemu_flush_queued_packets(qemu_get_queue(g->ncm_nic));
    }
}

/* ---------------------------------------------------------------------------
 * the netdev
 */

static bool ncm_can_receive(NetClientState *nc)
{
    DWC2State *s = qemu_get_nic_opaque(nc);
    DWC2Gadget *g = &s->gadget;

    return !g->ncm_up || g_queue_get_length(g->ncm_q) < NCM_QMAX;
}

static ssize_t ncm_receive(NetClientState *nc, const uint8_t *buf, size_t size)
{
    DWC2State *s = qemu_get_nic_opaque(nc);
    DWC2Gadget *g = &s->gadget;
    GByteArray *f;

    if (!g->ncm_up || size > NCM_FRAME_MAX || size < 14) {
        g->ncm_net_drop++;
        return size;                            /* no link: dropped */
    }
    f = g_byte_array_sized_new(size);
    g_byte_array_append(f, buf, size);
    g_queue_push_tail(g->ncm_q, f);
    return size;
}

static NetClientInfo dwc2_ncm_info = {
    .type = NET_CLIENT_DRIVER_NIC,
    .size = sizeof(NICState),
    .can_receive = ncm_can_receive,
    .receive = ncm_receive,
};

void dwc2_ncm_realize(DWC2State *s)
{
    DWC2Gadget *g = &s->gadget;

    dwc2_ncm_parse_reset(g);
    g->ncm_q = g_queue_new();
    if (!g->ncm_conf.peers.ncs[0]) {
        return;                                 /* no gadget-netdev */
    }
    qemu_macaddr_default_if_unset(&g->ncm_conf.macaddr);
    g->ncm_nic = qemu_new_nic(&dwc2_ncm_info, &g->ncm_conf, "dwc2-ncm-host",
                              NULL, &DEVICE(s)->mem_reentrancy_guard, s);
    qemu_format_nic_info_str(qemu_get_queue(g->ncm_nic),
                             g->ncm_conf.macaddr.a);
}
