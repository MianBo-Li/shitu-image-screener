# 拾图 · 绵绵有方

![拾图标志](image_screener/static/brand/logo.svg)

一个在 Windows 本机运行的图片筛选工具。适合逐张或批量浏览图片，将其标记为**保留、排除、待确认**，并在复核后按分类归档。图片和筛选记录保存在使用者自己的电脑上。

作者：**李绵博** · 绵绵有方  
**绵绵用心，事事有方。**

## 下载使用

从 [最新版本](https://github.com/MianBo-Li/shitu-image-screener/releases/latest) 下载 `Shitu_Windows_Portable_*.zip`，完整解压到可写目录，双击其中的 **启动筛图工具.cmd**。无需安装 Python；运行期间保留程序窗口。

在打开的页面选择自己的图片文件夹并扫描。勾选图片后选择保留、排除或待确认；分类会自动保存。归档前可分别设置排除与待确认图片的目标文件夹，并预览将要移动的文件。归档记录支持恢复。

完整操作步骤见 [使用说明](筛图工具使用说明.md)。

## 主要功能

- 缩略图大小可调，最大可一行显示一张；点击图片可放大查看。
- 支持单张、批量、快捷键分类，以及撤销最近一次分类。
- 支持按状态和文件名筛选；已归档的排除、待确认图片仍可回看。
- 分类时不移动原图；确认归档后才移动，归档前显示清单和目标路径。
- 归档后可从下一张未处理图片继续，避免页面补图打乱筛选进度。
- 使用本机浏览器显示界面，不需要上传图片。

## 从源码运行

需要 Windows、Python 3.10 或更新版本：

```powershell
python -m pip install -r image_screener/requirements.txt
./启动筛图工具.cmd
```

也可运行 `python image_screener/server.py`，然后打开启动窗口显示的本机地址。

构建 Windows 免安装包需要 64 位 Python，并安装打包依赖：

```powershell
python -m pip install -r image_screener/build-requirements.txt
python image_screener/build_windows.py --version 1.0.11
```

构建结果在 `releases` 目录。每次打包使用新版本号。

## 数据位置

使用者的图片、筛选数据库和归档结果**不包含**在本仓库或发布包中。运行后，程序旁的 `screener_data` 保存分类记录与缓存；默认归档目录为 `screened_out` 和 `needs_review`，也可在归档窗口为两类分别选择位置。备份时请同时备份原始图片、数据库及实际归档目录。

## 版权

Copyright © 李绵博。仓库目前未附开源许可证。
