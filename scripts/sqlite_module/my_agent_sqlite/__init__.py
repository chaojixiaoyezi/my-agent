# 解释器自带的 _sqlite3 是内建模块，查找时排在所有目录之前，放同名文件换不掉它，所以在最前面插一个查找器。
# 由同一个 wheel 里的 .pth 在解释器启动时导入（-I 的子进程同样执行）。只指向本包的库文件，不设退路：
# 库文件坏了就让 import sqlite3 报错；一个进程里先后用上两份 SQLite，关文件时同样会丢锁。
# 模块用途: 让本运行时的每个 Python 进程都加载带“关文件丢锁”修复的 SQLite。
import sys
from importlib.machinery import EXTENSION_SUFFIXES, ExtensionFileLoader, ModuleSpec

LIBRARY = f"{__path__[0]}/_sqlite3{EXTENSION_SUFFIXES[0]}"


class RepairedSqliteFinder:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name != "_sqlite3":
            return None
        spec = ModuleSpec(name, ExtensionFileLoader(name, LIBRARY), origin=LIBRARY)
        spec.has_location = True
        return spec


sys.meta_path.insert(0, RepairedSqliteFinder)
