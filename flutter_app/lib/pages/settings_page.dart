import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'dart:async';  // unawaited
import '../main.dart' show AuthGate, ThemeState;
import '../config.dart' show AppConfig;
import '../theme/suoke_theme.dart';
import '../services/api.dart';
import '../services/url_opener.dart';
import '../widgets/user_avatar.dart';

/// 用户设置页面
/// 对应 Web 端 settings.html
class SettingsPage extends StatefulWidget {
  const SettingsPage({super.key});

  @override
  State<SettingsPage> createState() => _SettingsPageState();
}

class _SettingsPageState extends State<SettingsPage> {
  final ApiClient _api = ApiClient();

  Map<String, dynamic>? _user;
  bool _loading = true;
  String? _error;

  // 通知开关
  bool _notifyReview = true;
  bool _notifyDaily = true;
  bool _notifyInspection = true;
  bool _notifyAgent = false;

  static const _notifyReviewKey = 'settings_notify_review';
  static const _notifyDailyKey = 'settings_notify_daily';
  static const _notifyInspectionKey = 'settings_notify_inspection';
  static const _notifyAgentKey = 'settings_notify_agent';

  @override
  void initState() {
    super.initState();
    _loadUser();
    _loadNotificationPrefs();
  }

  Future<void> _loadNotificationPrefs() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      if (mounted) {
        setState(() {
          _notifyReview = prefs.getBool(_notifyReviewKey) ?? true;
          _notifyDaily = prefs.getBool(_notifyDailyKey) ?? true;
          _notifyInspection = prefs.getBool(_notifyInspectionKey) ?? true;
          _notifyAgent = prefs.getBool(_notifyAgentKey) ?? false;
        });
      }
    } catch (_) {}
  }

  Future<void> _persistNotificationPref(String key, bool value) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setBool(key, value);
    } catch (_) {}
  }

  Future<void> _loadUser() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    final result = await _api.getCurrentUser();
    if (result.isSuccess && result.data != null) {
      setState(() => _user = Map<String, dynamic>.from(result.data as Map));
    } else {
      setState(() => _error = '用户信息加载失败');
    }
    setState(() => _loading = false);
  }

  Future<void> _logout() async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        backgroundColor: SuokeDesignTokens.card(context),
        title: Text('退出登录', style: TextStyle(color: SuokeDesignTokens.text(context))),
        content: Text('确定要退出登录吗？', style: TextStyle(color: SuokeDesignTokens.textSub(context))),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(ctx, false),
            child: Text('取消', style: TextStyle(color: SuokeDesignTokens.textSub(context))),
          ),
          TextButton(
            onPressed: () => Navigator.pop(ctx, true),
            child: const Text('退出', style: TextStyle(color: Color(0xFFE57373))),
          ),
        ],
      ),
    );
    if (confirmed == true) {
      final revoked = await _api.logout();
      if (!revoked) {
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            const SnackBar(content: Text('退出失败：服务器未确认注销登录状态，请检查网络后重试')),
          );
        }
        return;
      }
      // 清除 Passkey 注册标记和登录记录
      final prefs = await SharedPreferences.getInstance();
      await prefs.remove('passkey_registered');
      await prefs.remove('last_phone');
      if (mounted) {
        unawaited(Navigator.of(context).pushAndRemoveUntil(
          MaterialPageRoute(builder: (_) => const AuthGate()),
          (route) => false,
        ));
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: SuokeDesignTokens.bg(context),
      appBar: AppBar(
        backgroundColor: SuokeDesignTokens.card(context),
        title: Text('设置', style: TextStyle(color: SuokeDesignTokens.text(context), fontWeight: FontWeight.w600)),
        leading: IconButton(
          icon: Icon(Icons.arrow_back, color: SuokeDesignTokens.textSub(context)),
          onPressed: () => Navigator.pop(context),
          tooltip: '返回',
        ),
      ),
      body: _loading
          ? const Center(child: CircularProgressIndicator(color: SuokeDesignTokens.accent))
          : _error != null
              ? Center(
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Text(_error!, style: TextStyle(color: SuokeDesignTokens.textSub(context))),
                      const SizedBox(height: 12),
                      TextButton(onPressed: _loadUser, child: const Text('重试', style: TextStyle(color: SuokeDesignTokens.accent))),
                    ],
                  ),
                )
              : ListView(
                  padding: const EdgeInsets.fromLTRB(16, 16, 16, 40),
                  children: [
                    _buildProfileSection(),
                    const SizedBox(height: 16),
                    _buildThemeSection(),
                    const SizedBox(height: 16),
                    _buildNotificationSection(),
                    const SizedBox(height: 16),
                    _buildDangerSection(),
                  ],
                ),
    );
  }

  // ── 个人资料 ──

  Widget _buildProfileSection() {
    final phone = _user?['phone']?.toString() ?? '';
    final maskedPhone = phone.length >= 7 ? '${phone.substring(0, 3)}****${phone.substring(phone.length - 4)}' : phone;
    final name = _user?['name']?.toString() ?? _user?['username']?.toString() ?? '用户';
    final role = _user?['role']?.toString() ?? '';
    final roleLabel = _roleLabel(role);

    return _sectionCard(
      title: '个人资料',
      children: [
        // 头像 + 昵称（2026 手绘头像体系：点击打开选择器 → 宫格/相册/随机）
        Center(
          child: Column(
            children: [
              Semantics(
                button: true,
                label: '更换头像',
                child: GestureDetector(
                  onTap: () => showUserAvatarPicker(context),
                  child: Column(
                    children: [
                      const UserAvatar(size: 72),
                      const SizedBox(height: 6),
                      Text('点击更换头像',
                          style: TextStyle(
                              color: SuokeDesignTokens.textMutedClr(context),
                              fontSize: 11)),
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 12),
              Text(name, style: TextStyle(color: SuokeDesignTokens.text(context), fontSize: 18, fontWeight: FontWeight.w600)),
              const SizedBox(height: 4),
              Text('$roleLabel  ·  $maskedPhone', style: TextStyle(color: SuokeDesignTokens.textSub(context), fontSize: 13)),
            ],
          ),
        ),
        Divider(color: SuokeDesignTokens.textSub(context), height: 32),
        // 角色信息
        _settingRow(Icons.badge, '角色', roleLabel, trailing: _roleIcon(role)),
        _settingRow(Icons.phone_android, '手机号', maskedPhone),
        // 修改密码入口
        ListTile(
          leading: Icon(Icons.lock_outline, color: SuokeDesignTokens.textSub(context)),
          title: Text('修改密码', style: TextStyle(color: SuokeDesignTokens.text(context))),
          trailing: Icon(Icons.chevron_right, color: SuokeDesignTokens.textSub(context)),
          enabled: false,
        ),
      ],
    );
  }

  // ── 主题设置 ──

  Widget _buildThemeSection() {
    final themeState = context.watch<ThemeState>();
    final currentMode = themeState.mode;

    return _sectionCard(
      title: '主题设置',
      children: [
        // ignore: deprecated_member_use 以下 RadioListTile 的 groupValue/onChanged
        // 在 RadioGroup 祖先模式启用前仍用旧 API（Flutter 3.41 仍可用）
        RadioListTile<ThemeMode>(
          title: Text('跟随系统', style: TextStyle(color: SuokeDesignTokens.text(context), fontSize: 14)),
          subtitle: Text('自动切换深色/浅色模式', style: TextStyle(color: SuokeDesignTokens.textSub(context), fontSize: 12)),
          value: ThemeMode.system,
          groupValue: currentMode, // ignore: deprecated_member_use
          activeColor: SuokeDesignTokens.accent,
          onChanged: (v) => themeState.setMode(v!), // ignore: deprecated_member_use
        ),
        RadioListTile<ThemeMode>(
          title: Text('浅色模式', style: TextStyle(color: SuokeDesignTokens.text(context), fontSize: 14)),
          subtitle: Text('始终使用浅色主题', style: TextStyle(color: SuokeDesignTokens.textSub(context), fontSize: 12)),
          value: ThemeMode.light,
          groupValue: currentMode, // ignore: deprecated_member_use
          activeColor: SuokeDesignTokens.accent,
          onChanged: (v) => themeState.setMode(v!), // ignore: deprecated_member_use
        ),
        RadioListTile<ThemeMode>(
          title: Text('深色模式', style: TextStyle(color: SuokeDesignTokens.text(context), fontSize: 14)),
          subtitle: Text('始终使用深色主题', style: TextStyle(color: SuokeDesignTokens.textSub(context), fontSize: 12)),
          value: ThemeMode.dark,
          groupValue: currentMode, // ignore: deprecated_member_use
          activeColor: SuokeDesignTokens.accent,
          onChanged: (v) => themeState.setMode(v!), // ignore: deprecated_member_use
        ),
      ],
    );
  }

  // ── 通知设置 ──

  Widget _buildNotificationSection() {
    return _sectionCard(
      title: '通知设置',
      children: [
        _switchRow('待审批提醒', '收到变更单、结算等需要审批时通知', _notifyReview, (v) {
          setState(() => _notifyReview = v);
          _persistNotificationPref(_notifyReviewKey, v);
        }),
        _switchRow('施工日报', '每日施工进度汇总推送', _notifyDaily, (v) {
          setState(() => _notifyDaily = v);
          _persistNotificationPref(_notifyDailyKey, v);
        }),
        _switchRow('质检异常', '出现质量问题时立即通知', _notifyInspection, (v) {
          setState(() => _notifyInspection = v);
          _persistNotificationPref(_notifyInspectionKey, v);
        }),
        _switchRow('Agent 协作', 'AI Agent 协作更新通知', _notifyAgent, (v) {
          setState(() => _notifyAgent = v);
          _persistNotificationPref(_notifyAgentKey, v);
        }),
      ],
    );
  }

  // ── 其他（版本 / 公开文档 / 备案号 / 退出） ──

  Widget _buildDangerSection() {
    return _sectionCard(
      title: '其他',
      children: [
        ListTile(
          leading: Icon(Icons.info_outline, color: SuokeDesignTokens.textSub(context)),
          title: Text('版本', style: TextStyle(color: SuokeDesignTokens.text(context))),
          trailing: Text(AppConfig.appVersion, style: TextStyle(color: SuokeDesignTokens.textSub(context))),
        ),
        Divider(color: SuokeDesignTokens.textSub(context), height: 1),
        ListTile(
          leading: Icon(Icons.menu_book_outlined, color: SuokeDesignTokens.textSub(context)),
          title: Text('使用指南', style: TextStyle(color: SuokeDesignTokens.text(context))),
          trailing: Icon(Icons.chevron_right, color: SuokeDesignTokens.textSub(context)),
          onTap: () => openExternalUrl(context, PublicDocLinks.guide),
        ),
        ListTile(
          leading: Icon(Icons.privacy_tip_outlined, color: SuokeDesignTokens.textSub(context)),
          title: Text('隐私政策', style: TextStyle(color: SuokeDesignTokens.text(context))),
          trailing: Icon(Icons.chevron_right, color: SuokeDesignTokens.textSub(context)),
          onTap: () => openExternalUrl(context, PublicDocLinks.privacy),
        ),
        ListTile(
          leading: Icon(Icons.description_outlined, color: SuokeDesignTokens.textSub(context)),
          title: Text('服务条款', style: TextStyle(color: SuokeDesignTokens.text(context))),
          trailing: Icon(Icons.chevron_right, color: SuokeDesignTokens.textSub(context)),
          onTap: () => openExternalUrl(context, PublicDocLinks.terms),
        ),
        // 备案号（工信部合规：链接至备案管理系统）
        ListTile(
          leading: Icon(Icons.badge_outlined, color: SuokeDesignTokens.textSub(context)),
          title: Text('备案号', style: TextStyle(color: SuokeDesignTokens.text(context))),
          trailing: Text('滇ICP备2026015233号-2', style: TextStyle(color: SuokeDesignTokens.textSub(context), fontSize: 12)),
          onTap: () => openExternalUrl(context, PublicDocLinks.beian),
        ),
        Divider(color: SuokeDesignTokens.textSub(context), height: 1),
        ListTile(
          leading: const Icon(Icons.logout, color: Color(0xFFE57373)),
          title: const Text('退出登录', style: TextStyle(color: Color(0xFFE57373))),
          onTap: _logout,
        ),
      ],
    );
  }

  // ── UI 组件 ──

  Widget _sectionCard({required String title, required List<Widget> children}) {
    return Container(
      decoration: BoxDecoration(color: SuokeDesignTokens.card(context), borderRadius: BorderRadius.circular(12)),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(14, 14, 14, 4),
            child: Text(title, style: TextStyle(color: SuokeDesignTokens.textSub(context), fontSize: 12, fontWeight: FontWeight.w600)),
          ),
          ...children,
        ],
      ),
    );
  }

  Widget _settingRow(IconData icon, String label, String value, {Widget? trailing}) {
    return ListTile(
      leading: Icon(icon, color: SuokeDesignTokens.textSub(context)),
      title: Text(label, style: TextStyle(color: SuokeDesignTokens.text(context), fontSize: 14)),
      trailing: trailing ?? Text(value, style: TextStyle(color: SuokeDesignTokens.textSub(context), fontSize: 13)),
    );
  }

  Widget _switchRow(String title, String subtitle, bool value, Function(bool) onChanged) {
    return SwitchListTile(
      title: Text(title, style: TextStyle(color: SuokeDesignTokens.text(context), fontSize: 14)),
      subtitle: Text(subtitle, style: TextStyle(color: SuokeDesignTokens.textSub(context), fontSize: 12)),
      value: value,
      activeThumbColor: SuokeDesignTokens.accent,
      onChanged: onChanged,
    );
  }

  String _roleLabel(String role) {
    const labels = {
      'admin': '管理员',
      'homeowner': '业主',
      'designer': '设计师',
      'contractor': '施工方',
      'supplier': '供应商',
      'inspector': '监理',
      'electrician': '电工',
      'carpenter': '木工',
    };
    return labels[role] ?? role;
  }

  Widget _roleIcon(String role) {
    IconData icon;
    switch (role) {
      case 'admin': icon = Icons.admin_panel_settings; break;
      case 'homeowner': icon = Icons.home; break;
      case 'designer': icon = Icons.design_services; break;
      case 'contractor': icon = Icons.engineering; break;
      case 'supplier': icon = Icons.inventory; break;
      case 'inspector': icon = Icons.verified; break;
      case 'electrician': icon = Icons.electrical_services; break;
      case 'carpenter': icon = Icons.carpenter; break;
      default: icon = Icons.person;
    }
    return Icon(icon, color: SuokeDesignTokens.accent, size: 20);
  }
}
