# 中文字体包

- `NotoSansSC-Regular.otf`：Noto Sans CJK SC（Noto Sans 简体中文），SIL Open Font License 1.1，见 `OFL.txt`。
- 用途：Windows 工具机的系统界面、WinForms/GDI 程序、截图里的中文默认字体是西文，中文常显示成方块；
  启动工作流时把这份字体装进 `C:\Windows\Fonts` 并注册，同时把系统区域设为 zh-CN，保证中文正常显示与排版。
- 安装方式：`.github/workflows/ai-workers.yml` 在启动 worker 前执行
  `powershell -File worker/install_zh.ps1`；worker 自身启动时也会兜底检查一次。
