#!/usr/bin/env -S PYTHONPATH=../../../tools/extract-utils python3
#
# SPDX-FileCopyrightText: 2024 The LineageOS Project
# SPDX-License-Identifier: Apache-2.0
#

import struct
from pathlib import Path

from extract_utils.fixups_blob import (
    BlobFixupCtx,
    File,
    blob_fixup,
    blob_fixups_user_type,
)
from extract_utils.fixups_lib import (
    lib_fixups,
    lib_fixups_user_type,
)
from extract_utils.main import (
    ExtractUtils,
    ExtractUtilsModule,
)
from extract_utils.tools import (
    llvm_objdump_path,
)
from extract_utils.utils import (
    run_cmd,
)

namespace_imports = [
    'hardware/qcom-caf/sm8750',
    'hardware/qcom-caf/wlan',
    'hardware/xiaomi',
    'vendor/qcom/opensource/commonsys/display',
    'vendor/qcom/opensource/commonsys-intf/display',
    'vendor/qcom/opensource/dataservices',
    'vendor/qcom/opensource/display',
    'device/xiaomi/onyx',
]


def lib_fixup_vendor_suffix(lib: str, partition: str, *args, **kwargs):
    return f'{lib}_{partition}' if partition == 'vendor' else None


lib_fixups: lib_fixups_user_type = {
    **lib_fixups,
    (
        'vendor.qti.diaghal-V1-ndk',
        'vendor.qti.diaghal@1.0',
        'vendor.qti.hardware.wifidisplaysession_aidl-V1-ndk',
        'vendor.qti.ims.uceaidlservice-V1-ndk',
        'vendor.qti.ImsRtpService-V1-ndk',
        'vendor.qti.qccsyshal_aidl-V1-ndk',
        'vendor.qti.qccvndhal_aidl-V1-ndk',
    ): lib_fixup_vendor_suffix,
}


def blob_fixup_graphic_buffer_size(
    ctx: BlobFixupCtx,
    file: File,
    file_path: str,
    disassemble_symbols: [str],
    *args,
    **kwargs,
):
    for line in run_cmd(
        [
            llvm_objdump_path,
            f'--disassemble-symbols={",".join(disassemble_symbols)}',
            file_path,
        ]
    ).splitlines():
        line = line.split(maxsplit=5)
        if len(line) != 6:
            continue

        # The size of GraphicBuffer changed from 0x100 to 0xd30
        offset, _, instruction, register, value, _ = line
        if instruction == 'mov' and register[:-1] == 'w0' and value == '#0x100':
            with open(file_path, 'rb+') as f:
                f.seek(int(offset[:-1], 16))
                f.write(b'\x00\xa6\x81\x52')  # AArch64 mov w0, #0xd30


llvm_readelf_path = str(Path(llvm_objdump_path).with_name('llvm-readelf'))


def _elf_pt_loads(data: bytes) -> list[tuple[int, int, int, int]]:
    e_phoff = struct.unpack_from('<Q', data, 32)[0]
    e_phentsize, e_phnum = struct.unpack_from('<HH', data, 54)
    loads = []
    for i in range(e_phnum):
        off = e_phoff + i * e_phentsize
        p_type, _, p_offset, p_vaddr, _, p_filesz, p_memsz = struct.unpack_from(
            '<IIQQQQQ', data, off
        )
        if p_type == 1:
            loads.append((p_offset, p_vaddr, p_filesz, p_memsz))
    return loads


def _elf_va_to_foff(loads: list[tuple[int, int, int, int]], va: int) -> int:
    for p_offset, p_vaddr, p_filesz, _ in loads:
        if p_vaddr <= va < p_vaddr + p_filesz:
            return p_offset + (va - p_vaddr)
    raise RuntimeError(f'VA {va:#x} not mapped in any PT_LOAD file range')


def _elf_foff_to_va(loads: list[tuple[int, int, int, int]], foff: int) -> int:
    for p_offset, p_vaddr, p_filesz, _ in loads:
        if p_offset <= foff < p_offset + p_filesz:
            return p_vaddr + (foff - p_offset)
    raise RuntimeError(f'file offset {foff:#x} not mapped in any PT_LOAD')


def _encode_aarch64_b(src_va: int, target_va: int) -> bytes:
    diff = target_va - src_va
    assert diff % 4 == 0, f'unaligned branch diff {diff}'
    imm26 = (diff >> 2) & 0x03FFFFFF
    return struct.pack('<I', 0x14000000 | imm26)


def blob_fixup_elf_u32_symbol(
    ctx: BlobFixupCtx,
    file: File,
    file_path: str,
    symbol: str,
    new_val: int,
    *args,
    **kwargs,
):
    """Set an exported 4-byte .data log-level global to new_val."""
    out = run_cmd([llvm_readelf_path, '--dyn-syms', '--wide', file_path])
    sym_va = None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 8 and parts[6] != 'UND' and parts[7] == symbol:
            sym_va = int(parts[1], 16)
            break
    if sym_va is None:
        raise RuntimeError(f'{file_path}: exported symbol {symbol!r} not found')

    with open(file_path, 'rb+') as f:
        data = f.read()
        loads = _elf_pt_loads(data)
        foff = _elf_va_to_foff(loads, sym_va)
        f.seek(foff)
        f.write(struct.pack('<I', new_val))


def blob_fixup_set_log_level_err_only(
    ctx: BlobFixupCtx,
    file: File,
    file_path: str,
    symbol: str,
    *args,
    **kwargs,
):
    """Patch setPalLogLevel/setAgmLogLevel so level=1 sets mask 0x1 (ERR only)."""
    stub = run_cmd(
        [llvm_objdump_path, '-d', f'--disassemble-symbols={symbol}', file_path]
    )
    body_va = None
    for line in stub.splitlines():
        toks = line.split()
        if len(toks) >= 4 and toks[2] == 'b' and toks[3].startswith('0x'):
            body_va = int(toks[3], 16)
            break
    if body_va is None:
        raise RuntimeError(f'{file_path}: failed to resolve CFI target for {symbol}')

    body = run_cmd(
        [
            llvm_objdump_path,
            '-d',
            f'--start-address={body_va:#x}',
            f'--stop-address={body_va + 0x120:#x}',
            file_path,
        ]
    )
    insns = []
    for line in body.splitlines():
        toks = line.split()
        if len(toks) >= 4 and toks[0].endswith(':'):
            try:
                va = int(toks[0][:-1], 16)
                word = int(toks[1], 16)
            except ValueError:
                continue
            insns.append((va, word, toks[2], ' '.join(toks[3:])))

    eq_target = None
    for i in range(len(insns) - 1):
        _, _, m0, op0 = insns[i]
        _, _, m1, op1 = insns[i + 1]
        if m0 == 'cmp' and '#0x1' in op0 and m1 == 'b.eq':
            eq_target = int(op1.split()[0], 16)
            break
    if eq_target is None:
        raise RuntimeError(f'{file_path}: cmp #0x1 / b.eq not found in {symbol}')

    patch_va = None
    for va, word, m, op in insns:
        if eq_target <= va <= eq_target + 0x10 and m == 'mov' and 'w9,' in op:
            if word == 0x52800069:  # mov w9, #0x3
                patch_va = va
                break
            if word == 0x52800029:  # already mov w9, #0x1
                return
    if patch_va is None:
        raise RuntimeError(
            f'{file_path}: mov w9, #0x3 not found at {eq_target:#x} in {symbol}'
        )

    with open(file_path, 'rb+') as f:
        data = f.read()
        loads = _elf_pt_loads(data)
        foff = _elf_va_to_foff(loads, patch_va)
        f.seek(foff)
        f.write(struct.pack('<I', 0x52800029))


def blob_fixup_silence_log_by_string(
    ctx: BlobFixupCtx,
    file: File,
    file_path: str,
    needles: list[str],
    *args,
    **kwargs,
):
    """Silence hot-loop __android_log_print callsites by .rodata format string."""
    with open(file_path, 'rb') as f:
        data = f.read()
    loads = _elf_pt_loads(data)

    target_vas: dict[int, str] = {}
    for needle in needles:
        nb = needle.encode('utf-8')
        pos = data.find(nb)
        if pos < 0:
            raise RuntimeError(f'{file_path}: log string {needle!r} not found')
        while pos >= 0:
            s_off = pos
            while s_off > 0 and data[s_off - 1] != 0:
                s_off -= 1
            target_vas[_elf_foff_to_va(loads, s_off)] = needle
            pos = data.find(nb, pos + 1)

    disasm = run_cmd([llvm_objdump_path, '-d', file_path])
    insns: list[tuple[int, str, str]] = []
    for line in disasm.splitlines():
        t = line.lstrip()
        if ':' not in t:
            continue
        addr_s, rest = t.split(':', 1)
        if not addr_s or any(c not in '0123456789abcdefABCDEF' for c in addr_s):
            continue
        rest = rest.lstrip()
        toks = rest.split(None, 2)
        if len(toks) < 2 or len(toks[0]) != 8:
            continue
        va = int(addr_s, 16)
        mnem = toks[1]
        ops = toks[2].strip() if len(toks) >= 3 else ''
        insns.append((va, mnem, ops))

    va_to_idx = {va: i for i, (va, _, _) in enumerate(insns)}
    patches: list[tuple[int, bytes]] = []
    matched_needles: set[str] = set()

    reg_page: dict[str, int] = {}
    for i, (va, mnem, ops) in enumerate(insns):
        if mnem in ('bl', 'blr', 'ret', 'b'):
            reg_page.clear()
            continue
        str_va = None
        if mnem == 'adrp':
            p = [x.strip() for x in ops.split(',')]
            if len(p) >= 2:
                try:
                    reg_page[p[0]] = int(p[1].split()[0], 16)
                except ValueError:
                    pass
        elif mnem == 'add':
            p = [x.strip() for x in ops.split(',')]
            if len(p) >= 3 and p[1] in reg_page and p[2].startswith('#'):
                try:
                    off = int(p[2][1:].split()[0], 0)
                    str_va = reg_page[p[1]] + off
                except ValueError:
                    pass
        elif mnem == 'adr':
            p = [x.strip() for x in ops.split(',')]
            if len(p) >= 2:
                try:
                    str_va = int(p[1].split()[0], 16)
                except ValueError:
                    pass

        if str_va not in target_vas:
            continue
        needle = target_vas[str_va]
        for j in range(i + 1, min(len(insns), i + 13)):
            c_va, c_mnem, c_ops = insns[j]
            if c_mnem == 'bl' and '<__android_log_' in c_ops:
                patches.append((c_va, struct.pack('<I', 0x52800000)))
                matched_needles.add(needle)
                break
            if c_mnem == 'mov' and c_ops.startswith('w0, #0x0'):
                matched_needles.add(needle)
                break
            if c_mnem == 'b':
                try:
                    tgt = int(c_ops.split()[0], 16)
                except ValueError:
                    break
                t_idx = va_to_idx.get(tgt)
                if t_idx is not None:
                    if (
                        t_idx > 0
                        and insns[t_idx - 1][1] == 'bl'
                        and '<__android_log_' in insns[t_idx - 1][2]
                    ):
                        matched_needles.add(needle)
                        break
                    for k in range(t_idx, min(len(insns), t_idx + 4)):
                        k_va, k_mnem, k_ops = insns[k]
                        if k_mnem == 'bl' and '<__android_log_' in k_ops:
                            patches.append((c_va, _encode_aarch64_b(c_va, k_va + 4)))
                            matched_needles.add(needle)
                            break
                break
            if c_mnem in ('bl', 'blr', 'ret'):
                break

    missing = [n for n in needles if n not in matched_needles]
    if missing:
        raise RuntimeError(f'{file_path}: no log callsite matched for {missing}')

    if patches:
        with open(file_path, 'rb+') as f:
            for p_va, p_bytes in patches:
                f.seek(_elf_va_to_foff(loads, p_va))
                f.write(p_bytes)


blob_fixups: blob_fixups_user_type = {
    (
        'odm/lib64/libadaptivehdr.so',
        'odm/lib64/libcolortempmode.so',
        'odm/lib64/libdither.so',
        'odm/lib64/libflatmode.so',
        'odm/lib64/libhistprocess.so',
        'odm/lib64/libmiBrightness.so',
        'odm/lib64/libmiSensorCtrl.so',
        'odm/lib64/libpaperMode.so',
        'odm/lib64/librhytheyecare.so',
        'odm/lib64/libsdr2hdr.so',
        'odm/lib64/libsre.so',
        'odm/lib64/libtruetone.so',
        'odm/lib64/libvideomode.so',
        'vendor/lib64/hw/camera.qcom.so',
        'vendor/lib64/libgnss.so'
    ): blob_fixup()
        .replace_needed(
            'android.hardware.sensors-V2-ndk.so',
            'android.hardware.sensors-V3-ndk.so'
    ),
    (
        'vendor/etc/media_codecs_tuna_v0.xml',
        'vendor/etc/media_codecs_tuna_v0_without_dvenc.xml',
    ): blob_fixup()
        .regex_replace('.*media_codecs_(google_audio|google_c2|google_telephony|google_video|vendor_audio).*\n', ''),

    'odm/bin/hw/vendor.xiaomi.sensor.citsensorservice.aidl': blob_fixup()
        .replace_needed(
            'android.hardware.graphics.common-V5-ndk.so',
            'android.hardware.graphics.common-V7-ndk.so'
        )
        .replace_needed(
            'android.hardware.sensors-V2-ndk.so',
            'android.hardware.sensors-V3-ndk.so'
        )
        .replace_needed(
            'libtinyxml2.so',
            'libtinyxml2-v34.so'
    ),

    (
        'odm/etc/camera/enhance_motiontuning.xml',
        'odm/etc/camera/motiontuning.xml'
    ): blob_fixup()
        .regex_replace('xml=version', 'xml version'),

    'odm/lib64/camera/components/com.mi.node.tsskinbeautifier.so': blob_fixup()
        .call(
            blob_fixup_graphic_buffer_size,
            [
                'ChiNodeEntry',
            ],
        ),

    (
        'odm/lib64/camera/plugins/com.xiaomi.plugin.anchor.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlineawbideal.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlineb2y.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlineformatconvertor.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlinehdrraw2y.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlineheic.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlinei2y.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlinejpeg.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlinemfnr.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlinemlawb.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlinetintless.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlinetintlesshdr.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlineyuvreprocess.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.offlineyuvsplit.so',
        'odm/lib64/libmiXmlParser.so',
        'vendor/bin/hw/vendor.qti.camera.provider-service_64',
        'vendor/bin/hw/vendor.qti.hardware.display.composer-service',
        'vendor/bin/poweropt-service',
        'vendor/lib64/libaodoptfeature.so',
        'vendor/lib64/libapengine.so',
        'vendor/lib64/libaudiocloudctrl.so',
        'vendor/lib64/libcamxcoreutils.so',
        'vendor/lib64/libcamxods.so',
        'vendor/lib64/liblearningmodule.so',
        'vendor/lib64/libmicamera_aidl_provider.so',
        'vendor/lib64/libpowercore.so',
        'vendor/lib64/libpsmoptfeature.so',
        'vendor/lib64/libsdmclient.so',
        'vendor/lib64/libsimulation.so',
        'vendor/lib64/libstandbyfeature.so',
        'vendor/lib64/soundfx/libquasar.so'
    ): blob_fixup()
        .replace_needed(
            'libtinyxml2.so',
            'libtinyxml2-v34.so'
    ),

    'odm/lib64/camera/plugins/com.xiaomi.plugin.beautydeformation.so': blob_fixup()
        .call(
            blob_fixup_graphic_buffer_size,
            [
                '_ZN23BeautyDeformationPlugin13processBufferEP11ImageParamsS1_S1_NSt3__110shared_ptrI10MiMetadataEES1_S1_',
            ],
        ),

    'odm/lib64/camera/plugins/com.xiaomi.plugin.filter.so': blob_fixup()
        .call(
            blob_fixup_graphic_buffer_size,
            [
                '_ZN12FilterPlugin14processRequestEP18ProcessRequestInfo',
            ],
        ),

    (
        'odm/lib64/camera/plugins/com.xiaomi.plugin.gainmap.so',
        'odm/lib64/camera/plugins/com.xiaomi.plugin.jpegrAggr.so'
    ): blob_fixup()
        .replace_needed(
            'libultrahdr.so',
            'libultrahdr_prebuilt.so'
    ),

    'odm/lib64/camera/plugins/com.xiaomi.plugin.skinbeautifierpreview.so': blob_fixup()
        .call(
            blob_fixup_graphic_buffer_size,
            [
                '_ZN27SkinBeautifierPreviewPlugin13processBufferEP11ImageParamsS1_NSt3__110shared_ptrI10MiMetadataEEP18ProcessRequestInfo',
            ],
        ),

    'odm/lib64/camera/plugins/com.xiaomi.plugin.tsskinbeautifier.so': blob_fixup()
        .call(
            blob_fixup_graphic_buffer_size,
            [
                '_ZN20SkinBeautifierPlugin13processBufferEP11ImageParamsS1_NSt3__110shared_ptrI10MiMetadataEES1_S1_',
            ],
        ),

    'odm/lib64/hw/displayfeature.default.so': blob_fixup()
        .replace_needed(
            'android.hardware.sensors-V2-ndk.so',
            'android.hardware.sensors-V3-ndk.so'
        )
        .replace_needed(
            'libtinyxml2.so',
            'libtinyxml2-v34.so'
    ),

    (
        'odm/lib64/libAncHumanPreviewBokeh.so',
        'odm/lib64/libMiEmojiEffect.so',
        'odm/lib64/libMiVideoFilter.so',
        'odm/lib64/libTrueSight.so',
        'odm/lib64/libwa_widelens_undistort.so',
        'vendor/lib64/libMiPhotoFilter.so'
    ): blob_fixup()
        .clear_symbol_version('AHardwareBuffer_allocate')
        .clear_symbol_version('AHardwareBuffer_describe')
        .clear_symbol_version('AHardwareBuffer_isSupported')
        .clear_symbol_version('AHardwareBuffer_lock')
        .clear_symbol_version('AHardwareBuffer_lockPlanes')
        .clear_symbol_version('AHardwareBuffer_release')
        .clear_symbol_version('AHardwareBuffer_unlock'),

    (
        'odm/lib64/libaudioroute_ext.so',
        'vendor/lib64/libmcs.so',
        'vendor/lib64/libmikaraoke.so',
        'vendor/lib64/libtiantongpal.so'
    ): blob_fixup()
        .replace_needed(
            'libaudioroute.so',
            'libaudioroute-v34.so'
    ),

    'system_ext/etc/vintf/manifest/vendor.qti.qesdsys.service.xml': blob_fixup()
        .regex_replace(r'(?s)^.*?(?=<manifest)', ''),

    'system_ext/lib64/libwfdmmsrc_system.so': blob_fixup()
        .add_needed('libgui_shim.so'),

    'system_ext/lib64/libwfdnative.so': blob_fixup()
        .add_needed('libbinder_shim.so')
        .add_needed('libinput_shim.so')
        .remove_needed('android.hidl.base@1.0.so'),

    'vendor/bin/system_dlkm_modprobe.sh': blob_fixup()
        .regex_replace(
            r'for kernel_ver_dir in \$\{system_dlkm_dir\}/\*;',
            'for kernel_ver_dir in ${system_dlkm_dir} ${system_dlkm_dir}/*;',
        ),

    'vendor/etc/sensors/hals.conf': blob_fixup()
        .regex_replace('.*vl53l8.*\n?', ''),

    'vendor/etc/seccomp_policy/qesdksec.policy': blob_fixup()
        .add_line_if_missing('lseek: 1')
        .add_line_if_missing('exit_group: 1'),

    'vendor/lib64/android.hardware.bluetooth.audio-impl_prebuilt.so': blob_fixup()
        .replace_needed(
            'libbluetooth_audio_session_aidl.so',
            'libbluetooth_audio_session_aidl_prebuilt.so'
    ),

    (
        'vendor/lib64/camera/components/com.qti.node.dewarp.so',
        'vendor/lib64/hw/com.qti.chi.override.so',
        'vendor/lib64/libcamximageformatutils.so',
        'vendor/lib64/libchifeature2.so',
        'vendor/lib64/libqvrservice.so',
        'vendor/lib64/vendor.qti.hardware.camera.offlinecamera-service-impl.so'
    ): blob_fixup()
        .replace_needed(
            'android.hardware.graphics.allocator-V1-ndk.so',
            'android.hardware.graphics.allocator-V2-ndk.so'
    ),

    (
        'vendor/lib64/soundfx/liblvacfsprocessingaidl.so',
        'vendor/lib64/soundfx/libdlbvolaidl.so',
     ): blob_fixup()
        .replace_needed('android.media.audio.common.types-V4-ndk.so', 'android.media.audio.common.types-V3-ndk.so')
        .replace_needed('android.hardware.audio.effect-V2-ndk.so', 'android.hardware.audio.effect-V3-ndk.so'),

    'vendor/lib64/hw/libaudiocorehal.qti.so': blob_fixup()
        .binary_regex_replace(
            rb'\x00ro\.miui\.build\.region\x00',
            b'\x00ro.vendor.miui.zones\x00',
        ),

    'vendor/lib64/hw/libaudioeffecthal.qti.so': blob_fixup()
        .replace_needed(
            'android.media.audio.common.types-V6-ndk.so',
            'android.media.audio.common.types-V3-ndk.so'
        )
        .replace_needed(
            'libtinyxml2.so',
            'libtinyxml2-v34.so'
    ),

    (
        'vendor/lib64/libVoiceSdk.so',
        'vendor/lib64/libcapiv2uvvendor.so',
        'vendor/lib64/liblistensoundmodel2vendor.so'
    ): blob_fixup()
        .replace_needed(
            'libtensorflowlite_c.so',
            'libtensorflowlite_c_vendor.so'
    ),

    'vendor/lib64/libaudioserviceexampleimpl.so': blob_fixup()
        .add_needed('libaudioutils_shim.so')
        .replace_needed(
            'android.hardware.bluetooth.audio-impl.so',
            'android.hardware.bluetooth.audio-impl_prebuilt.so'
        )
        .replace_needed(
            'libbluetooth_audio_session_aidl.so',
            'libbluetooth_audio_session_aidl_prebuilt.so'
        )
        .replace_needed(
            'libaudio_aidl_conversion_common_ndk.so',
            'libaudio_aidl_conversion_common_ndk_prebuilt.so'
        )
        .replace_needed(
            'android.media.audio.common.types-V6-ndk.so',
            'android.media.audio.common.types-V3-ndk.so'
    ),

    'vendor/lib64/libcameraopt.so': blob_fixup()
        .add_needed('libprocessgroup_shim.so'),

    'vendor/lib64/libcom.xiaomi.grallocutils.so': blob_fixup()
        .call(
            blob_fixup_graphic_buffer_size,
            [
                '_Z21allocateGraphicBufferjjim',
                '_Z29createGraphicBufferFromHandlejjimjPK13native_handle',
                '_ZN12GrallocUtils19createGrallocBufferEjjimjPK13native_handleP16GrallocBufHandle',
            ],
        ),

    'vendor/lib64/libcom.xiaomi.mawutils.so': blob_fixup()
        .call(
            blob_fixup_graphic_buffer_size,
            [
                '_ZN18MAWBufferAllocator18AllocGraphicBufferEjjijPPcRi',
            ],
        ),

    'vendor/lib64/libgpu_tonemapper.so': blob_fixup()
        .call(
            blob_fixup_graphic_buffer_size,
            [
                '_ZN15EGLImageWrapper4wrapEPKv',
            ],
        ),

    'vendor/lib64/libmicamera_hal_core.so': blob_fixup()
        .replace_needed(
            'libtinyxml2.so',
            'libtinyxml2-v34.so',
        )
        .call(
            blob_fixup_graphic_buffer_size,
            [
                '_ZN5mihal11ImageBufferC2EjjimNSt3__112basic_stringIcNS1_11char_traitsIcEENS1_9allocatorIcEEEE',
                '_ZN5mihal11ImageBufferC2EjjimPK13native_handle',
                '_ZN5mihal7SessionC2ERKNS0_10CreateInfoE',
                '_ZN5mihal12StreamWraper14requestBuffersEjRNSt3__16vectorIPNS_18StreamBufferWraperENS1_9allocatorIS4_EEEE',
                '_ZThn8_N5mihal12VendorCamera19getStreamByStreamIdEi',
            ],
        ),

    'vendor/lib64/libqcodec2_core.so': blob_fixup()
        .add_needed('libcodec2_shim.so')
        .replace_needed(
            'android.hardware.graphics.common-V5-ndk.so',
            'android.hardware.graphics.common-V7-ndk.so'
    ),

    'vendor/lib64/libqcrilNrVoiceModule.so': blob_fixup()
        .sig_replace('a1 00 80 52 22', 'a1 00 80 52 02'),

    'vendor/lib64/libultrahdr_prebuilt.so': blob_fixup()
        .replace_needed(
            'libjpegdecoder.so',
            'libjpegdecoder_prebuilt.so'
        )
        .replace_needed(
            'libjpegencoder.so',
            'libjpegencoder_prebuilt.so'
    ),

    'vendor/lib64/libwfdmmsrc_proprietary.so': blob_fixup()
        .replace_needed(
            'android.media.audio.common.types-V2-ndk.so',
            'android.media.audio.common.types-V3-ndk.so'
    ),

    'vendor/lib64/vendor.libdpmframework.so': blob_fixup()
        .add_needed('libhidlbase_shim.so'),

    'odm/bin/hw/vendor.xiaomi.hw.touchfeature-service': blob_fixup()
        .replace_needed(
            'android.hardware.sensors-V2-ndk.so',
            'android.hardware.sensors-V3-ndk.so',
        )
        .call(
            blob_fixup_silence_log_by_string,
            ['%s: send hand detect result %d'],
            need_tmp_dir=False,
        ),

    'odm/etc/audio/sku_tuna/resourcemanager_tuna_mtp.xml': blob_fixup()
        .regex_replace(
            r'(<usecase>\n\s*<name>PAL_STREAM_VOIP_RX</name>\n\s*<bit_width>16</bit_width>\n\s*)<priority>3</priority>(\n\s*<channels>2</channels>\n\s*<snd_device_name>speaker</snd_device_name>)',
            r'\1<priority>2</priority>\2',
        )
        .regex_replace(
            r'(<name>PAL_STREAM_VOIP_TX</name>\s*<policies>\s*<ec_ref>\s*)(?!\s*<disabled_stream>PAL_STREAM_LOW_LATENCY)',
            r'\1<disabled_stream>PAL_STREAM_LOW_LATENCY</disabled_stream>\n                        <disabled_stream>PAL_STREAM_ULTRA_LOW_LATENCY</disabled_stream>\n                        <disabled_stream>PAL_STREAM_VOIP_RX</disabled_stream>\n                        ',
        ),

    'odm/etc/izat_device.conf': blob_fixup()
        .regex_replace(r'(?m)^FREE_WIFI_SCAN_INJECT=BASIC$', 'FREE_WIFI_SCAN_INJECT=DISABLED')
        .regex_replace(r'(?m)^SUPL_WIFI=BASIC$', 'SUPL_WIFI=DISABLED')
        .regex_replace(r'(?m)^WIFI_SUPPLICANT_INFO=BASIC$', 'WIFI_SUPPLICANT_INFO=DISABLED'),

    'odm/etc/usecaseKvManager.xml': blob_fixup()
        .regex_replace(
            r'(<keys_and_values StreamType="PAL_STREAM_VOIP_TX" CustomConfig="(?:dual-mic|quad-mic|nn-sm)")>>',
            r'\1>',
        )
        .regex_replace(
            r'(<devicepp id="PAL_DEVICE_IN_SPEAKER_MIC">\n)',
            r'\1'
            '            <keys_and_values StreamType="PAL_STREAM_LOW_LATENCY,PAL_STREAM_ULTRA_LOW_LATENCY">\n'
            '                <!-- DEVICETX - SPEAKER_MIC -->\n'
            '                <graph_kv key="0xA3000000" value="0xA3000001"/>\n'
            '                <!-- DEVICEPP_TX - DEVICEPP_TX_RECORDING_DUALADC -->\n'
            '                <graph_kv key="0xAD000000" value="0xAD000200"/>\n'
            '            </keys_and_values>\n'
            '            <keys_and_values StreamType="PAL_STREAM_LOW_LATENCY,PAL_STREAM_ULTRA_LOW_LATENCY" CustomConfig="dual-mic">\n'
            '                <!-- DEVICETX - SPEAKER_MIC -->\n'
            '                <graph_kv key="0xA3000000" value="0xA3000001"/>\n'
            '                <!-- DEVICEPP_TX - DEVICEPP_TX_AUDIO_FLUENCE_ENDFIRE -->\n'
            '                <graph_kv key="0xAD000000" value="0xAD000003"/>\n'
            '            </keys_and_values>\n',
        ),

    (
        'odm/firmware/o10u_nova_csot_thp_config.ini',
        'odm/firmware/o10u_nova_tm_thp_config.ini',
        'recovery/root/vendor/odm/firmware/o10u_nova_csot_thp_config.ini',
        'recovery/root/vendor/odm/firmware/o10u_nova_tm_thp_config.ini',
    ): blob_fixup()
        .regex_replace(r'(?m)^(\s*game_long_side_for_horizon)=\d+$', r'\1=20')
        .regex_replace(r'(?m)^(\s*game_short_size_for_horizon)=\d+$', r'\1=20')
        .regex_replace(r'(?m)^(\s*game_new_corner_size)=\d+$', r'\1=40'),

    'odm/lib64/libclient2slpi.notifier.so': blob_fixup()
        .call(
            blob_fixup_silence_log_by_string,
            ['Sensor: notify citsensorservice to trigger cwb'],
            need_tmp_dir=False,
        ),

    'odm/lib64/libtouchreport_hal.so': blob_fixup()
        .call(blob_fixup_elf_u32_symbol, 'hal_log_level', 1, need_tmp_dir=False),

    'odm/lib64/libtouchreport_alg.so': blob_fixup()
        .call(blob_fixup_elf_u32_symbol, 'alg_log_level', 1, need_tmp_dir=False),

    'vendor/bin/nv_mac': blob_fixup()
        .sig_replace(
            'fd 7b 45 a9 ff 43 02 91 bf 23 03 d5 c0 03 5f d6',
            'fd 7b 45 a9 ff 43 02 91 c8 0b 80 d2 01 00 00 d4',
        ),

    'vendor/etc/libnfc-nxp.conf': blob_fixup()
        .regex_replace(r'(?m)^(NXPLOG_[A-Z_]+_LOGLEVEL)=0x0[34](\s*)$', r'\1=0x01\2')
        .regex_replace(r'(?m)^(NFC_DEBUG_ENABLED)=1(\s*)$', r'\1=0\2'),

    'vendor/lib64/libagm.so': blob_fixup()
        .replace_needed(
            'libaudioroute.so',
            'libaudioroute-v34.so',
        )
        .call(blob_fixup_elf_u32_symbol, 'agm_log_lvl', 1, need_tmp_dir=False)
        .call(blob_fixup_set_log_level_err_only, 'setAgmLogLevel', need_tmp_dir=False),

    'vendor/lib64/libar-pal.so': blob_fixup()
        .replace_needed(
            'libaudioroute.so',
            'libaudioroute-v34.so',
        )
        .call(blob_fixup_elf_u32_symbol, 'pal_log_lvl', 1, need_tmp_dir=False)
        .call(blob_fixup_set_log_level_err_only, 'setPalLogLevel', need_tmp_dir=False),

    'vendor/lib64/libgrallocutils.so': blob_fixup()
        .call(
            blob_fixup_silence_log_by_string,
            ['Explicit UBWC formats such as'],
            need_tmp_dir=False,
        ),

    'vendor/lib64/liblx-osal.so': blob_fixup()
        .call(blob_fixup_elf_u32_symbol, 'ar_log_lvl', 1, need_tmp_dir=False),
}  # fmt: skip

module = ExtractUtilsModule(
    'onyx',
    'xiaomi',
    blob_fixups=blob_fixups,
    lib_fixups=lib_fixups,
    namespace_imports=namespace_imports,
    add_firmware_proprietary_file=True,
)

if __name__ == '__main__':
    utils = ExtractUtils.device(module)
    utils.run()
