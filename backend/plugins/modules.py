"""Import relative Python modules from the same snapshot that was approved."""

import importlib.abc
import importlib.util
from pathlib import PurePosixPath


class PackageModules(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, namespace, directory, files):
        self.namespace = namespace
        self.directory = directory
        self.files = files

    def resolve(self, fullname):
        if fullname == self.namespace:
            return None, True
        relative = fullname.removeprefix(self.namespace + ".").replace(".", "/")
        init = relative + "/__init__.py"
        if init in self.files:
            return init, True
        module = relative + ".py"
        if module in self.files:
            return module, False
        if any(
            PurePosixPath(relative) in PurePosixPath(file).parents
            for file in self.files
        ):
            return None, True
        raise ModuleNotFoundError(fullname, name=fullname)

    def find_spec(self, fullname, path=None, target=None):
        if fullname == self.namespace or fullname.startswith(self.namespace + "."):
            _, is_package = self.resolve(fullname)
            return importlib.util.spec_from_loader(
                fullname, self, is_package=is_package
            )
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        path, _ = self.resolve(module.__name__)
        if path is not None:
            module.__file__ = str(self.directory / path)
            exec(compile(self.files[path], module.__file__, "exec"), vars(module))
