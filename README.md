# 快乐跑步

校园跑虚拟定位小工具（Windows + iPhone），点按钮就能完成一次跑步，不用敲命令。

## 下载使用

去本仓库的 Releases 页面下载 快乐跑步.exe，双击打开。Python 和 pymobiledevice3 都打进去了，不用再装。

第一次打开会弹出设置向导，一步步带你过三关：

1. 安装 iTunes（苹果的手机驱动，装一次就行）
2. 连接手机（数据线连 iPhone，解锁并点“信任此电脑”）
3. 开启开发者模式（手机：设置 → 隐私与安全 → 开发者模式）

然后按顺序点：① 连接手机 → ② 定到起点 → 手机上开始跑步并扫脸 → 选路线点 ③ 开始跑步 → 跑完点“恢复真实位置”。

## 从源码运行

```bat
pip install pymobiledevice3
启动快乐跑步.bat
```

## 打包

推送到 main 分支后，GitHub Actions 自动用 PyInstaller 打包，自检通过后发布到 Releases。

## 路线文件

gpx/ 里是跑步路线（GPX）：test-1km.gpx 是测试用，run-01 ~ run-10 是正式的 10 次路线。
