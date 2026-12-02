"""PyInstaller hook for onnxruntime.

把 onnxruntime 的扩展模块和动态库一起收进安装包。没装 onnxruntime 时 PyInstaller
不会加载这个 hook，源码运行和未装依赖的开发机都不受影响。
"""

from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

hiddenimports = collect_submodules("onnxruntime")
binaries = collect_dynamic_libs("onnxruntime")
