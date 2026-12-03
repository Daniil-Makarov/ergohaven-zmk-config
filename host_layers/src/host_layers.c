/*
 * Layers switched by the host computer over Raw HID.
 *
 * The host watchers (Hyprland: ~/nix, Windows: host/windows/) send 32-byte
 * Raw HID output reports. ergohaven's dongle_screen owns 0xAA..0xAC, so the
 * commands here start at 0xB0.
 *
 * 0xB0 HOST_LAYER_CMD: layer on/off, e.g. Blender while it has focus.
 *   byte 1  layer index from the keymap
 *   byte 2  1 = on, 0 = off
 *
 * 0xB1 OS_LAYOUT_CMD: active OS keyboard layout, to keep the En/Ru layers in
 * sync when the layout changed without this keyboard (another keyboard, OS
 * boot or switch while the dongle stayed powered).
 *   byte 1  layout index: 0 = first (us) -> En, else -> Ru
 *           (CONFIG_ZMK_HOST_LAYERS_LAYOUT_LAYER on)
 * The keyboard's own En/Ru keys stay the primary way to switch: they change
 * the OS layout in the key stream itself (F13/F14). The host's echo of such a
 * switch lags behind, and a stale echo of the previous switch could flip the
 * layer back for a moment, so layout reports are ignored for
 * CONFIG_ZMK_HOST_LAYERS_LAYOUT_GUARD_MS after the layer changed locally.
 *
 * Requested layers are kept on: &to (the En/Ru switch macros) deactivates
 * every layer, so they are re-activated right after any layer change. The
 * host repeats the current state every few seconds; without a refresh for
 * CONFIG_ZMK_HOST_LAYERS_TIMEOUT_MS (watcher stopped, host rebooted into the
 * other OS, dongle unplugged) all requested layers go off.
 *
 * Raw HID reports arrive in the USB / BLE stack context, so the keymap is
 * only touched from the system work queue.
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

#include <raw_hid/events.h>
#include <zmk/event_manager.h>
#include <zmk/events/layer_state_changed.h>
#include <zmk/keymap.h>

LOG_MODULE_DECLARE(zmk, CONFIG_ZMK_LOG_LEVEL);

#define HOST_LAYER_CMD 0xB0
#define OS_LAYOUT_CMD 0xB1
#define LAYOUT_LAYER CONFIG_ZMK_HOST_LAYERS_LAYOUT_LAYER

static atomic_t requested; // bitmask of layer indices the host wants on

// OS layout sync: the wanted state of LAYOUT_LAYER, -1 = nothing pending.
static atomic_t layout_wanted = ATOMIC_INIT(-1);
// Uptime of the last LAYOUT_LAYER change not made by this module.
static int64_t layout_local_change_ms = INT64_MIN / 2;
// Set while this module itself changes layers (all on the system work queue).
static bool applying;

static void apply_work_handler(struct k_work *work) {
    uint32_t want = (uint32_t)atomic_get(&requested);
    static uint32_t applied;

    applying = true;

    atomic_val_t layout = atomic_set(&layout_wanted, -1);
    if (layout >= 0 && k_uptime_get() - layout_local_change_ms >=
                           CONFIG_ZMK_HOST_LAYERS_LAYOUT_GUARD_MS) {
        if (layout && !zmk_keymap_layer_active(LAYOUT_LAYER)) {
            LOG_INF("host_layers: OS layout %ld, layer %d on", layout, LAYOUT_LAYER);
            zmk_keymap_layer_activate(LAYOUT_LAYER);
        } else if (!layout && zmk_keymap_layer_active(LAYOUT_LAYER)) {
            LOG_INF("host_layers: OS layout 0, layer %d off", LAYOUT_LAYER);
            zmk_keymap_layer_deactivate(LAYOUT_LAYER);
        }
    }

    for (uint8_t layer = 0; layer < ZMK_KEYMAP_LAYERS_LEN && layer < 32; layer++) {
        bool on = want & BIT(layer);
        if (on && !zmk_keymap_layer_active(layer)) {
            zmk_keymap_layer_activate(layer);
        } else if (!on && (applied & BIT(layer)) && zmk_keymap_layer_active(layer)) {
            // Only turn off what this module turned on.
            zmk_keymap_layer_deactivate(layer);
        }
    }
    applied = want;
    applying = false;
}

static K_WORK_DEFINE(apply_work, apply_work_handler);

static void timeout_work_handler(struct k_work *work) {
    if (atomic_get(&requested)) {
        LOG_INF("host_layers: no refresh from the host, dropping layers");
        atomic_set(&requested, 0);
        k_work_submit(&apply_work);
    }
}

static K_WORK_DELAYABLE_DEFINE(timeout_work, timeout_work_handler);

static int raw_hid_listener(const zmk_event_t *eh) {
    const struct raw_hid_received_event *ev = as_raw_hid_received_event(eh);
    if (!ev || ev->length < 3) {
        return ZMK_EV_EVENT_BUBBLE;
    }

    if (ev->data[0] == OS_LAYOUT_CMD) {
        atomic_set(&layout_wanted, ev->data[1] ? 1 : 0);
        k_work_submit(&apply_work);
        return ZMK_EV_EVENT_BUBBLE;
    }

    if (ev->data[0] != HOST_LAYER_CMD) {
        return ZMK_EV_EVENT_BUBBLE;
    }

    uint8_t layer = ev->data[1];
    bool on = ev->data[2] != 0;
    if (layer >= ZMK_KEYMAP_LAYERS_LEN || layer >= 32) {
        LOG_WRN("host_layers: layer %d out of range", layer);
        return ZMK_EV_EVENT_BUBBLE;
    }

    if (on) {
        atomic_or(&requested, BIT(layer));
    } else {
        atomic_and(&requested, ~BIT(layer));
    }
    k_work_reschedule(&timeout_work, K_MSEC(CONFIG_ZMK_HOST_LAYERS_TIMEOUT_MS));
    k_work_submit(&apply_work);

    return ZMK_EV_EVENT_BUBBLE;
}

ZMK_LISTENER(host_layers_raw_hid, raw_hid_listener);
ZMK_SUBSCRIPTION(host_layers_raw_hid, raw_hid_received_event);

static int layer_listener(const zmk_event_t *eh) {
    const struct zmk_layer_state_changed *ev = as_zmk_layer_state_changed(eh);
    if (ev && ev->layer == LAYOUT_LAYER && !applying) {
        layout_local_change_ms = k_uptime_get();
    }
    // Something (usually &to) switched a requested layer off: put it back.
    if (ev && !ev->state && ev->layer < 32 && (atomic_get(&requested) & BIT(ev->layer))) {
        k_work_submit(&apply_work);
    }

    return ZMK_EV_EVENT_BUBBLE;
}

ZMK_LISTENER(host_layers_layer, layer_listener);
ZMK_SUBSCRIPTION(host_layers_layer, zmk_layer_state_changed);
