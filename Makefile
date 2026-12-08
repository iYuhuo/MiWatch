# luci-app-mi-device-monitor
# 小米路由在线设备监控（LuCI ucode 架构，适配 OpenWrt 23.05 / 24.10+）

include $(TOPDIR)/rules.mk

PKG_NAME:=luci-app-mi-device-monitor
PKG_VERSION:=1.24
PKG_RELEASE:=1
PKG_LICENSE:=Apache-2.0
PKG_MAINTAINER:=luci-app-mi-device-monitor contributors

LUCI_TITLE:=小米路由设备监控（新设备钉钉/Bark 告警）
LUCI_DESCRIPTION:=通过小米路由后台 API 读取全部在线设备（含 WiFi 终端），新设备接入时推送到钉钉或 Bark。
LUCI_PKGARCH:=all
LUCI_DEPENDS:=+luci-base +curl +jq

# 依赖 openssl-util 仅为钉钉加签，缺失时脚本自动降级为关键词校验
PKG_PO_VERSION:=$(PKG_VERSION)-r$(PKG_RELEASE)
override VERSION:=$(PKG_VERSION)-r$(PKG_RELEASE)

define Package/$(PKG_NAME)/conffiles
/etc/config/mi-device-monitor
endef

define Package/$(PKG_NAME)/postinst
#!/bin/sh
[ -n "$${IPKG_INSTROOT}" ] || {
	# 建事件接收用的 uhttpd 第二实例 + 生成密钥 + 迁移对账周期（幂等）
	[ -x /usr/lib/mdm/setup-uhttpd.sh ] && /usr/lib/mdm/setup-uhttpd.sh
	# 升级时把新增配置项补进 /etc/config（uci-defaults 只在首次安装时跑）
	[ -x /etc/uci-defaults/90_luci-app-mi-device-monitor ] && /etc/uci-defaults/90_luci-app-mi-device-monitor 2>/dev/null
	/etc/init.d/mi-device-monitor enable 2>/dev/null
	/etc/init.d/mi-device-monitor start 2>/dev/null
	rm -f /tmp/luci-indexcache.* 2>/dev/null
	/etc/init.d/rpcd reload 2>/dev/null
	/etc/init.d/uhttpd restart 2>/dev/null
}
exit 0
endef

include $(TOPDIR)/feeds/luci/luci.mk

# call BuildPackage - OpenWrt buildroot signature
