"""Shims so gltest direct mode (genlayer-test 0.30.x) runs this contract's
pinned SDK runner, including on Windows.

* The pinned std lib keeps calldata/Address in `genlayer.py`, while gltest
  looks for `genlayer.calldata`. Importing either goes through the `genlayer`
  package init, which reads the GenVM message from fd 0 - before gltest has
  written it. So the encoder is imported once in the SDK's docs mode (no
  message read) and the message-dependent modules are dropped again so the
  contract import reads the real message.
* On Windows the temp file cannot be unlinked while open, and fd 0 must be
  binary or a 0x1A byte reads as end of file.
"""

import os
import sys

from gltest.direct import loader

_inject = loader._inject_message_to_fd0


def _sdk_py():
    if "genlayer.py.calldata" not in sys.modules:
        os.environ["GENERATING_DOCS"] = "true"
        try:
            import genlayer.py.calldata  # noqa: F401
            import genlayer.py.types  # noqa: F401
        finally:
            del os.environ["GENERATING_DOCS"]
        for name in list(sys.modules):
            if name == "genlayer" or name.startswith(("genlayer.gl", "genlayer._internal")):
                del sys.modules[name]
        # gltest imports these under their newer top-level names.
        import genlayer.py.storage._internal.generate  # noqa: F401
        for new, old in (("types", "types"), ("calldata", "calldata"), ("storage", "storage"),
                         ("storage._internal", "storage._internal"),
                         ("storage._internal.generate", "storage._internal.generate")):
            sys.modules[f"genlayer.{new}"] = sys.modules[f"genlayer.py.{old}"]
    return sys.modules["genlayer.py.calldata"], sys.modules["genlayer.py.types"].Address


def _inject_message(vm) -> None:
    real_unlink = os.unlink

    def unlink(path, *a, **kw):
        try:
            real_unlink(path, *a, **kw)
        except PermissionError:
            pass  # Windows: still open as fd 0

    os.unlink = unlink
    try:
        _inject(vm)
    finally:
        os.unlink = real_unlink
    if sys.platform == "win32":
        import msvcrt
        msvcrt.setmode(0, os.O_BINARY)


def _allocate_contract(contract_cls, vm, *args, **kwargs):
    # Same as the SDK's inmem_allocate, but on the VM's storage manager
    # (this runner keeps storage under genlayer.py.storage).
    from genlayer.py.storage import ROOT_SLOT_ID
    from genlayer.py.storage._internal.generate import ORIGINAL_INIT_ATTR, _storage_build

    td = _storage_build(contract_cls, {})
    instance = td.get(vm._storage.get_store_slot(ROOT_SLOT_ID), 0)
    init = getattr(getattr(td, "cls", None) or contract_cls, "__init__", None)
    if init is not None:
        init = getattr(init, ORIGINAL_INIT_ATTR, init)
        init(instance, *args, **kwargs)
    return instance


_patch_nondet = loader._patch_run_nondet_for_direct_mode


def _patch_run_nondet_for_direct_mode():
    # gltest patches `genlayer.vm`; this runner keeps it at `genlayer.gl.vm`.
    import genlayer.gl.vm

    sys.modules["genlayer.vm"] = genlayer.gl.vm
    _patch_nondet()
    # Route run_nondet_unsafe through the same capturing runner, so
    # vm.run_validator() can replay the validator.
    genlayer.gl.vm.run_nondet_unsafe = genlayer.gl.vm.run_nondet


def _refresh_gl_message(self) -> None:
    # This runner keeps the parsed message on genlayer.gl (message and
    # message_raw); keep both in step with vm.sender / vm.warp().
    glmod = sys.modules.get("genlayer.gl")
    if glmod is None or not isinstance(getattr(glmod, "message_raw", None), dict):
        return
    Address = sys.modules["genlayer.py.types"].Address

    def addr(a):
        return Address(a) if isinstance(a, bytes) else a

    raw = dict(glmod.message_raw)
    raw.update(sender_address=addr(self.sender), origin_address=addr(self.origin),
               value=self._value, chain_id=self._chain_id)
    if self._datetime:
        raw["datetime"] = self._datetime
    glmod.message_raw = raw
    glmod.message = glmod.message._replace(sender_address=raw["sender_address"],
                                           origin_address=raw["origin_address"])


from gltest.direct.vm import VMContext  # noqa: E402

VMContext._refresh_gl_message = _refresh_gl_message
loader._patch_run_nondet_for_direct_mode = _patch_run_nondet_for_direct_mode
loader._allocate_contract = _allocate_contract
loader.import_calldata = lambda: _sdk_py()[0]
loader.import_address = lambda: _sdk_py()[1]
loader._inject_message_to_fd0 = _inject_message
