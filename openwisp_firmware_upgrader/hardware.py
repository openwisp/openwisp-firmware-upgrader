"""
Mapping between hardware models and firwmare image
This if focused on OpenWrt only for now, but it should
be possible to add support for different embedded
systems in the future.
"""

from collections import OrderedDict

from . import settings as app_settings

if app_settings.CUSTOM_OPENWRT_IMAGES:
    OPENWRT_FIRMWARE_IMAGE_MAP = OrderedDict(app_settings.CUSTOM_OPENWRT_IMAGES)
else:  # pragma: no cover
    OPENWRT_FIRMWARE_IMAGE_MAP = OrderedDict()

OPENWRT_FIRMWARE_IMAGE_MAP.update(
    OrderedDict(
        (
            (
                "ar71xx-generic-cf-e320n-v2-squashfs-sysupgrade.bin",
                {
                    "label": "COMFAST CF-E320N v2 (OpenWrt 19.07 and earlier)",
                    "boards": ("COMFAST CF-E320N v2",),
                },
            ),
            (
                "ath79-generic-comfast_cf-e375ac-squashfs-sysupgrade.bin",
                {
                    "label": "COMFAST CF-E375AC",
                    "boards": ("COMFAST CF-E375AC",),
                },
            ),
            (
                "dongwon_dw02-412h-128m-squashfs-sysupgrade.bin",
                {
                    "label": "Dongwon T&I DW02-412H (128M) / KT GiGA WiFi home (128M)",
                    "boards": ("DW02-412H-128M-NAND",),
                },
            ),
            (
                "ipq807x-generic-edgecore_eap102-squashfs-sysupgrade.bin",
                {
                    "label": "Edgecore EAP102",
                    "boards": ("Edgecore EAP102",),
                },
            ),
            (
                "ipq40xx-generic-engenius_eap1300-squashfs-sysupgrade.bin",
                {
                    "label": "EnGenius EAP1300",
                    "boards": ("EnGenius EAP1300",),
                },
            ),
            (
                "realtek-rtl838x-engenius_ews2910p-squashfs-sysupgrade.bin",
                {
                    "label": "EnGenius EWS2910P",
                    "boards": ("EnGenius EWS2910P",),
                },
            ),
            (
                "mpc85xx-p1020-extreme-networks_ws-ap3825i-squashfs-sysupgrade.bin",
                {
                    "label": "Extreme Networks WS-AP3825i",
                    "boards": ("Extreme Networks WS-AP3825i",),
                },
            ),
            (
                "ath79-nand-glinet_gl-ar300m-nand-squashfs-sysupgrade.bin",
                {
                    "label": "GL.iNet GL-AR300M (NAND)",
                    "boards": ("GL.iNet GL-AR300M (NAND)",),
                },
            ),
            (
                "ramips-mt76x8-gl-mt300n-v2-squashfs-sysupgrade.bin",
                {"label": "GL.iNet GL-MT300N-V2", "boards": ("GL-MT300N-V2",)},
            ),
            (
                "ipq40xx-chromium-google_wifi-squashfs-sysupgrade.bin",
                {
                    "label": "Google WiFi (Gale)",
                    "boards": ("Google WiFi (Gale)",),
                },
            ),
            (
                "mvebu-cortexa9-linksys_wrt1900acs-squashfs-sysupgrade.img",
                {"label": "Linksys WRT1900ACS", "boards": ("Linksys WRT1900ACS",)},
            ),
            (
                "mvebu-cortexa9-linksys_wrt3200acm-squashfs-sysupgrade.img",
                {"label": "Linksys WRT3200ACM", "boards": ("Linksys WRT3200ACM",)},
            ),
            (
                "ipq40xx-mikrotik-mikrotik_wap-ac-squashfs-sysupgrade.bin",
                {"label": "MikroTik wAP ac", "boards": ("MikroTik wAP ac",)},
            ),
            (
                "ramips-mt7621-mikrotik_routerboard-m33g-squashfs-sysupgrade.bin",
                {
                    "label": "MikroTik RouterBOARD M33G",
                    "boards": ("MikroTik RouterBOARD M33G",),
                },
            ),
            (
                "mediatek-filogic-netgear_wax220-squashfs-sysupgrade.bin",
                {
                    "label": "Netgear WAX220",
                    "boards": ("Netgear WAX220",),
                },
            ),
            (
                "ath79-generic-netgear_wndap360-squashfs-sysupgrade.bin",
                {
                    "label": "Netgear WNDAP360",
                    "boards": ("Netgear WNDAP360",),
                },
            ),
            (
                "brcm2708-bcm2709-rpi-2-ext4-sysupgrade.img.gz",
                {
                    "label": "Raspberry Pi 2 Model B",
                    "boards": (
                        "Raspberry Pi 2 Model B Rev 1.0",
                        "Raspberry Pi 2 Model B Rev 1.1",
                        "Raspberry Pi 2 Model B Rev 1.2",
                    ),
                },
            ),
            (
                "brcm2708-bcm2710-rpi-3-ext4-sysupgrade.img.gz",
                {
                    "label": "Raspberry Pi 3 Model B",
                    "boards": ("Raspberry Pi 3 Model B Rev 1.2",),
                },
            ),
            (
                "ramips-mt7621-tplink_archer-ax23-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer AX23 v1",
                    "boards": ("TP-Link Archer AX23 v1",),
                },
            ),
            (
                "ar71xx-generic-archer-c7-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer C7 v1 (OpenWrt 19.07 and earlier)",
                    "boards": ("tplink,archer-c7-v1",),
                },
            ),
            (
                "ath79-generic-tplink_archer-c7-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer C7 v1 (OpenWrt 19.07 and later)",
                    "boards": ("tplink,archer-c7-v1",),
                },
            ),
            (
                "ar71xx-generic-archer-c7-v2-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer C7 v2 (OpenWrt 19.07 and earlier)",
                    "boards": ("TP-Link Archer C7 v2", "TP-Link Archer C7 v3"),
                },
            ),
            (
                "ath79-generic-tplink_archer-c7-v2-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer C7 v2 (OpenWrt 19.07 and later)",
                    "boards": ("TP-Link Archer C7 v2", "TP-Link Archer C7 v3"),
                },
            ),
            (
                "ar71xx-generic-archer-c7-v4-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer C7 v4 (OpenWrt 19.07 and earlier)",
                    "boards": ("TP-Link Archer C7 v4",),
                },
            ),
            (
                "ath79-generic-tplink_archer-c7-v4-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer C7 v4 (OpenWrt 19.07 and later)",
                    "boards": ("TP-Link Archer C7 v4",),
                },
            ),
            (
                "ar71xx-generic-archer-c7-v5-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer C7 v5 (OpenWrt 19.07 and earlier)",
                    "boards": ("TP-Link Archer C7 v5",),
                },
            ),
            (
                "ath79-generic-tplink_archer-c7-v5-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer C7 v5 (OpenWrt 19.07 and later)",
                    "boards": ("TP-Link Archer C7 v5",),
                },
            ),
            (
                "ramips-mt76x8-tplink_archer-c50-v4-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link Archer C50 v4",
                    "boards": ("TP-Link Archer C50 v4",),
                },
            ),
            (
                "ar71xx-generic-cpe210-220-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link CPE210 v1 (OpenWrt 19.07 and earlier)",
                    "boards": ("TP-Link CPE210 v1", "TP-LINK CPE220 v1"),
                },
            ),
            (
                "ath79-generic-tplink_cpe210-v2-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link CPE210 v2",
                    "boards": ("TP-Link CPE210 v2",),
                },
            ),
            (
                "ath79-generic-tplink_cpe210-v3-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link CPE210 v3",
                    "boards": ("TP-Link CPE210 v3",),
                },
            ),
            (
                "ath79-generic-tplink_cpe510-v3-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link CPE510 v3",
                    "boards": ("TP-Link CPE510 v3",),
                },
            ),
            (
                "ath79-generic-tplink_eap225-outdoor-v3-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link EAP225-Outdoor v3",
                    "boards": ("TP-Link EAP225-Outdoor v3",),
                },
            ),
            (
                "ath79-generic-tplink_tl-mr6400-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link TL-MR6400 v1",
                    "boards": ("TP-Link TL-MR6400 v1",),
                },
            ),
            (
                "ramips-mt76x8-tplink_tl-mr6400-v4-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link TL-MR6400 v4",
                    "boards": ("TP-Link TL-MR6400 v4",),
                },
            ),
            (
                "ramips-mt76x8-tplink_tl-mr6400-v5-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link TL-MR6400 v5",
                    "boards": ("TP-Link TL-MR6400 v5",),
                },
            ),
            (
                "ramips-mt76x8-tplink_tl-mr6400-v7-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link TL-MR6400 v7",
                    "boards": ("TP-Link TL-MR6400 v7",),
                },
            ),
            (
                "ar71xx-generic-tl-wdr3600-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link WDR3600 v1 (OpenWrt 19.07 and earlier)",
                    "boards": ("TP-Link TL-WDR3600 v1",),
                },
            ),
            (
                "ath79-generic-tplink_tl-wdr3600-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link WDR3600 v1 (OpenWrt 19.07 and later)",
                    "boards": ("TP-Link TL-WDR3600 v1",),
                },
            ),
            (
                "ar71xx-generic-tl-wdr4300-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link WDR4300 v1 (OpenWrt 19.07 and earlier)",
                    "boards": ("TP-Link TL-WDR4300 v1",),
                },
            ),
            (
                "ath79-generic-tplink_tl-wdr4300-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link WDR4300 v1 (OpenWrt 19.07 and later)",
                    "boards": ("TP-Link TL-WDR4300 v1",),
                },
            ),
            (
                "ar71xx-generic-tl-wdr4300-v1-il-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link WDR4300 v1 Israel Version (OpenWrt 19.07 and earlier)",
                    "boards": ("TP-LINK TL-WDR4300 v1 (IL)",),
                },
            ),
            (
                "ath79-generic-tplink_tl-wdr4300-v1-il-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link WDR4300 v1 Israel Version (OpenWrt 19.07 and later)",
                    "boards": ("TP-LINK TL-WDR4300 v1 (IL)",),
                },
            ),
            (
                "ar71xx-generic-tl-wr2543-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link WR2543N/ND (OpenWrt 19.07 and earlier)",
                    "boards": ("TP-Link TL-WR2543N/ND",),
                },
            ),
            (
                "ath79-generic-tplink_tl-wr2543-v1-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link WR2543N/ND (OpenWrt 19.07 and later)",
                    "boards": ("TP-Link TL-WR2543N/ND",),
                },
            ),
            (
                "ramips-mt76x8-tplink_tl-wr902ac-v3-squashfs-sysupgrade.bin",
                {
                    "label": "TP-Link TL-WR902AC v3",
                    "boards": ("TP-Link TL-WR902AC v3",),
                },
            ),
            (
                "ar71xx-generic-ubnt-airrouter-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti AirRouter (OpenWrt 19.07 and earlier)",
                    "boards": ("Ubiquiti AirRouter",),
                },
            ),
            (
                "ath79-generic-ubnt_airrouter-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti AirRouter (OpenWrt 19.07 and later)",
                    "boards": ("Ubiquiti AirRouter",),
                },
            ),
            (
                "octeon-generic-ubnt_edgerouter-lite-squashfs-sysupgrade.tar",
                {
                    "label": "Ubiquiti EdgeRouter Lite",
                    "boards": ("Ubiquiti EdgeRouter Lite",),
                },
            ),
            # Nanostation Loco M XW AR71XX
            (
                "ar71xx-generic-ubnt-loco-m-xw-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Nanostation Loco M2 - XW (OpenWrt 19.07 and earlier)",
                    "boards": ("Ubiquiti Loco XW",),
                },
            ),
            # Nanostation Loco M XM ATH79
            (
                "ath79-generic-ubnt_nanostation-loco-m-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Nanostation Loco M (OpenWrt 19.07 and later)",
                    "boards": ("Ubiquiti Nanostation Loco M",),
                },
            ),
            (
                "ath79-tiny-ubnt_nanostation-loco-m-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Nanostation Loco M (OpenWrt, ath79-tiny)",
                    "boards": ("Ubiquiti Nanostation Loco M (XM)",),
                },
            ),
            # Nanostation Loco M XW ATH79
            (
                "ath79-generic-ubnt_nanostation-loco-m-xw-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Nanostation Loco M - XW (OpenWrt 19.07 and later)",
                    "boards": ("Ubiquiti Nanostation Loco M (XW)",),
                },
            ),
            # Nanostation M XW AR71XX
            (
                "ar71xx-generic-ubnt-nano-m-xw-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Nanostation M - XW (OpenWrt 19.07 and earlier)",
                    "boards": ("Ubiquiti Nano M XW",),
                },
            ),
            # Nanostation M XM AR71XX
            (
                "ar71xx-generic-ubnt-nano-m-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Nanostation M (OpenWrt 19.07 and earlier)",
                    "boards": (
                        "Ubiquiti Nano-M",
                        "Ubiquiti NanoStation M2",
                        "Ubiquiti NanoStation M5",
                        "Ubiquiti NanoStation loco M2",
                        "Ubiquiti NanoStation loco M5",
                    ),
                },
            ),
            # Nanostation M XW ATH79
            (
                "ath79-generic-ubnt_nanostation-m-xw-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Nanostation M - XW (OpenWrt 19.07 and later)",
                    "boards": (
                        "Ubiquiti Nanostation M (XW)",
                        "Ubiquiti Nanostation M XW",
                    ),
                },
            ),
            # Nanostation M XM ATH79
            (
                "ath79-generic-ubnt_nanostation-m-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Nanostation M (OpenWrt 19.07 and later)",
                    "boards": ("Ubiquiti Nanostation M",),
                },
            ),
            (
                "ath79-tiny-ubnt_nanostation-m-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Nanostation M (OpenWrt ath79-tiny)",
                    "boards": ("Ubiquiti Nanostation M (XM)",),
                },
            ),
            # Bullet XW AR71XX
            (
                "ar71xx-generic-ubnt-bullet-m-xw-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Picostation Bullet XW (OpenWrt 19.07 and earlier)",
                    "boards": ("Ubiquiti Bullet-M XW",),
                },
            ),
            # Picostation M2HP & Bullet AR71XX
            (
                "ar71xx-generic-ubnt-bullet-m-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Picostation M2HP & Bullet (OpenWrt 19.07 and earlier)",
                    "boards": (
                        "Ubiquiti Bullet-M",
                        "Ubiquiti PicoStation M2",
                        "Ubiquiti PicoStation M2HP",
                    ),
                },
            ),
            # Picostation M ATH79
            (
                "ath79-generic-ubnt_picostation-m-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Picostation M (OpenWrt 19.07 and later)",
                    "boards": ("Ubiquiti Picostation M",),
                },
            ),
            (
                "ath79-tiny-ubnt_picostation-m-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Picostation M (OpenWrt, ath79-tiny)",
                    "boards": ("Picostation M (XM)",),
                },
            ),
            # Ubiquiti Unifi 6 Plus
            (
                "mediatek-filogic-ubnt_unifi-6-plus-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti UniFi 6 Plus",
                    "boards": ("Ubiquiti UniFi 6 Plus"),
                },
            ),
            # Ubiquiti Unifi 6 Lite
            (
                "ramips-mt7621-ubnt_unifi-6-lite-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti UniFi 6 Lite",
                    "boards": ("Ubiquiti UniFi 6 Lite"),
                },
            ),
            # Ubiquiti Unifi 6 LR
            (
                "mediatek-mt7622-ubnt_unifi-6-lr-v1-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Unifi 6 LR v1",
                    "boards": ("Ubiquiti UniFi 6 LR v1"),
                },
            ),
            (
                "mediatek-mt7622-ubnt_unifi-6-lr-v2-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Unifi 6 LR v2",
                    "boards": ("Ubiquiti UniFi 6 LR v2"),
                },
            ),
            (
                "mediatek-mt7622-ubnt_unifi-6-lr-v3-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Unifi 6 LR v3",
                    "boards": ("Ubiquiti UniFi 6 LR v3"),
                },
            ),
            # Ubiquiti Unifi AP
            (
                "ath79-generic-ubnt_unifi-ap-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti UniFi AP (OpenWRT 19.07 and later)",
                    "boards": ("Ubiquiti UniFi", "Ubiquiti UniFi AP"),
                },
            ),
            # Ubiquiti UniFi AP LR ATH79
            (
                "ath79-generic-ubnt_unifi-ap-lr-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti UniFi AP-LR",
                    "boards": ("Ubiquiti UniFi", "Ubiquiti UniFi AP LR"),
                },
            ),
            # Ubiquiti UniFi AC LR ATH79
            (
                "ath79-generic-ubnt_unifiac-lr-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti UniFi AC-LR (OpenWrt 19.07 and later)",
                    "boards": ("Ubiquiti UniFi AC LR",),
                },
            ),
            # Unifi AC Mesh AR71XX
            (
                "ar71xx-generic-ubnt-unifiac-mesh-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Unifi AC Mesh (OpenWrt 19.07 and earlier)",
                    "boards": (
                        "Ubiquiti UniFi AC-Mesh",
                        "Ubiquiti UniFi-AC-MESH",
                        "Ubiquiti UniFi-AC-LITE/MESH",
                    ),
                },
            ),
            # Unifi AC Mesh ATH79
            (
                "ath79-generic-ubnt_unifiac-mesh-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Unifi AC Mesh (OpenWrt 19.07 and later)",
                    "boards": (
                        "Ubiquiti UniFi AC Mesh",
                        "Ubiquiti UniFi AC-Mesh",
                        "Ubiquiti UniFi-AC-MESH",
                        "Ubiquiti UniFi-AC-LITE/MESH",
                    ),
                },
            ),
            # Unifi AC Mesh Pro AR71XX
            (
                "ar71xx-generic-ubnt-unifiac-mesh-pro-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Unifi AC Mesh-Pro (OpenWrt 19.07 and earlier)",
                    "boards": ("Ubiquiti UniFi AC-Mesh-Pro",),
                },
            ),
            # Unifi AC Mesh Pro ATH79
            (
                "ath79-generic-ubnt_unifiac-mesh-pro-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti Unifi AC Mesh-Pro (OpenWrt 19.07 and later)",
                    "boards": ("Ubiquiti UniFi AC-Mesh Pro",),
                },
            ),
            # Unifi AC Pro ATH79
            (
                "ath79-generic-ubnt_unifiac-pro-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti UniFi AC Pro (OpenWrt 19.07 and later)",
                    "boards": ("Ubiquiti UniFi AC Pro", "Ubiquiti UniFi-AC-PRO"),
                },
            ),
            # Unifi AP Pro ATH79
            (
                "ath79-generic-ubnt_unifi-ap-pro-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti UniFi AP Pro (OpenWrt 19.07 and later)",
                    "boards": ("Ubiquiti UniFi AP Pro",),
                },
            ),
            # Unifi AP Pro AR71XX
            (
                "ar71xx-generic-ubnt-uap-pro-squashfs-sysupgrade.bin",
                {
                    "label": "Ubiquiti UniFi AP Pro (OpenWrt 19.07 and earlier)",
                    "boards": ("Ubiquiti UAP Pro",),
                },
            ),
            (
                "ramips-mt7621-yuncore_ax820-squashfs-sysupgrade.bin",
                {
                    "label": "YunCore AX820",
                    "boards": ("YunCore AX820",),
                },
            ),
            (
                "ramips-mt76x8-yuncore_cpe200-squashfs-sysupgrade.bin",
                {
                    "label": "YunCore CPE200",
                    "boards": ("Yuncore CPE200",),
                },
            ),
            (
                "ramips-mt7621-yuncore_g720-squashfs-sysupgrade.bin",
                {
                    "label": "YunCore G720",
                    "boards": ("YunCore G720",),
                },
            ),
            (
                "ramips-mt76x8-yuncore_m300-squashfs-sysupgrade.bin",
                {
                    "label": "YunCore M300",
                    "boards": ("Yuncore M300",),
                },
            ),
            (
                "ar71xx-generic-xd3200-squashfs-sysupgrade.bin",
                {
                    "label": "YunCore XD3200 (OpenWrt 19.07 and earlier)",
                    "boards": ("YunCore XD3200",),
                },
            ),
            (
                "ramips-mt7620-zbtlink_zbt-we1026-5g-16m-squashfs-sysupgrade.bin",
                {
                    "label": "Zbtlink ZBT-WE1026-5G (16M)",
                    "boards": ("Zbtlink ZBT-WE1026-5G (16M)",),
                },
            ),
            (
                "ramips-mt7620-zbtlink_zbt-we826-16m-squashfs-sysupgrade.bin",
                {
                    "label": "Zbtlink ZBT-WE826 (16M)",
                    "boards": ("Zbtlink ZBT-WE826 (16M)",),
                },
            ),
            (
                "ramips-mt7620-zbtlink_zbt-we826-32m-squashfs-sysupgrade.bin",
                {
                    "label": "Zbtlink ZBT-WE826 (32M)",
                    "boards": ("Zbtlink ZBT-WE826 (32M)",),
                },
            ),
            (
                "ramips-mt7621-zbt-wg3526-16M-squashfs-sysupgrade.bin",
                {
                    "label": "Zbtlink ZBT-WG3526 (16M)",
                    "boards": ("ZBT-WG3526 (16M)", "Zbtlink ZBT-WG3526 (16M)"),
                },
            ),
            (
                "ramips-mt7621-zbt-wg3526-32M-squashfs-sysupgrade.bin",
                {
                    "label": "Zbtlink ZBT-WG3526 (32M)",
                    "boards": ("ZBT-WG3526 (32M)", "Zbtlink ZBT-WG3526 (32M)"),
                },
            ),
            (
                "x86-64-generic-squashfs-combined-efi.img.gz",
                {
                    "label": "Generic x86/64 (UEFI)",
                    "boards": ("x86_64_efi",),
                },
            ),
            (
                "x86-64-generic-squashfs-combined.img.gz",
                {
                    "label": "Generic x86/64 (BIOS)",
                    "boards": (
                        "x86_64",
                        "PC Engines APU2",
                        "PC Engines apu2",
                        "PC Engines apu6",
                    ),
                },
            ),
            (
                "x86-64-combined-squashfs.img.gz",
                {
                    "label": "VMware, Inc. VMware Virtual Platform",
                    "boards": ("VMware, Inc. VMware Virtual Platform",),
                },
            ),
            (
                "x86-generic-generic-squashfs-combined.img.gz",
                {
                    "label": "Generic x86/32 bit",
                    "boards": ("x86",),
                },
            ),
            (
                "x86-geode-generic-squashfs-combined.img.gz",
                {
                    "label": "x86 Geode(TM) Integrated Processor by AMD",
                    "boards": ("Geode(TM) Integrated Processor by AMD PCS", "Alix 2D2"),
                },
            ),
        )
    )
)

if not app_settings.OPENWRT_AR71XX_ENABLED:
    for key, info in list(OPENWRT_FIRMWARE_IMAGE_MAP.items()):
        if key.startswith("ar71xx-"):
            continue
        label = info["label"]
        for suffix in (" (OpenWrt 19.07 and later)", " (OpenWRT 19.07 and later)"):
            label = label.replace(suffix, "")
        # copy to avoid changing the dicts of OPENWISP_CUSTOM_OPENWRT_IMAGES
        OPENWRT_FIRMWARE_IMAGE_MAP[key] = dict(info, label=label)

# OpenWrt only for now, in the future we'll merge
# different dictionaries representing different firmwares
# eg: AirOS, Raspbian
FIRMWARE_IMAGE_MAP = OPENWRT_FIRMWARE_IMAGE_MAP

# Image types which can't be used for new firmware images: they are still
# in FIRMWARE_IMAGE_MAP, in the choices and in REVERSE_FIRMWARE_IMAGE_MAP,
# so that the images uploaded before they were disabled keep working
DISABLED_FIRMWARE_IMAGE_TYPES = frozenset(
    key
    for key in FIRMWARE_IMAGE_MAP
    if not app_settings.OPENWRT_AR71XX_ENABLED and key.startswith("ar71xx-")
)

# Allows getting type from image board
REVERSE_FIRMWARE_IMAGE_MAP = {}
# Choices used in model
FIRMWARE_IMAGE_TYPE_CHOICES = []

for key, info in FIRMWARE_IMAGE_MAP.items():
    FIRMWARE_IMAGE_TYPE_CHOICES.append((key, info["label"]))
    for board in info["boards"]:
        REVERSE_FIRMWARE_IMAGE_MAP[board] = key
