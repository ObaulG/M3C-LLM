import os
import sys
import traceback
import importlib
import importlib.abc

import psutil


def rss():
    return psutil.Process(os.getpid()).memory_info().rss / 1024 / 1024


class Spy(importlib.abc.MetaPathFinder):
    suspects = {"torch", "transformers", "sentence_transformers", "numba",
                "llvmlite", "fastembed", "onnxruntime", "tensorflow"}

    def __init__(self):
        self.seen = set()

    def find_spec(self, name, path=None, target=None):
        root = name.split(".")[0]
        if root in self.suspects and root not in self.seen:
            self.seen.add(root)
            print(f"\n>>> PREMIER import de '{root}' (RSS {rss():.0f} Mo), chaîne d'import :")
            traceback.print_stack(limit=25)
        return None


sys.meta_path.insert(0, Spy())

before = rss()
importlib.import_module("langchain_mistralai")
print(f"\nlangchain_mistralai : +{rss() - before:.0f} Mo")

print("\nModules lourds présents dans sys.modules :")
for mod in sorted(Spy.suspects):
    print(f"  {mod:25s} : {'OUI' if mod in sys.modules else 'non'}")