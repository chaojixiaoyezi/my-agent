# 解释器自带的 _sqlite3 和 _json 在标准库目录里（更早的版本编在解释器内），查找时都排在 site-packages 之前，放同名文件换不掉，
# 所以在最前面插一个查找器。由同一个 wheel 里的 .pth 在解释器启动时导入（-I 的子进程同样执行），文件名以 0 开头，排在别的 .pth 前面。
# 只指向本包的库文件，不设退路：库文件坏了就让导入报错；一个进程里先后用上两份 SQLite，关文件时同样会丢锁。
# 模块用途: 让本运行时的每个 Python 进程都加载修复过的 _sqlite3（关文件丢锁）和 _json（别的线程改对象时 json.dumps 段错误）。
import sys
from importlib.machinery import EXTENSION_SUFFIXES, ExtensionFileLoader, ModuleSpec

FOLDER = __path__[0]
NAMES = frozenset({"_sqlite3", "_json"})


class RepairedModuleFinder:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name not in NAMES:
            return None
        library = f"{FOLDER}/{name}{EXTENSION_SUFFIXES[0]}"
        spec = ModuleSpec(name, ExtensionFileLoader(name, library), origin=library)
        spec.has_location = True
        return spec


sys.meta_path.insert(0, RepairedModuleFinder)
