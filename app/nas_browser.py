"""Browse a configured Windows NAS namespace without falling back to local disks."""
import ntpath
import os
import sys


def normalize(value):
    value=value.strip().replace('/','\\').rstrip('\\')
    parts=value[2:].split('\\') if value.startswith('\\\\') else []
    if not parts or any(not p or p in {'.','..'} or ':' in p for p in parts):
        raise ValueError('NAS 入口需为 UNC 路径，例如 \\\\192.168.101.31 或 \\\\192.168.101.31\\照片')
    return value


def shares(server):
    if sys.platform!='win32':raise ValueError('服务器共享列表仅支持 Windows；其他系统请使用已挂载目录')
    import ctypes
    from ctypes import wintypes
    class Share(ctypes.Structure):
        _fields_=[('name',wintypes.LPWSTR),('type',wintypes.DWORD),('remark',wintypes.LPWSTR)]
    api=ctypes.WinDLL('Netapi32.dll')
    enum=api.NetShareEnum
    enum.argtypes=[wintypes.LPWSTR,wintypes.DWORD,ctypes.POINTER(ctypes.c_void_p),wintypes.DWORD,ctypes.POINTER(wintypes.DWORD),ctypes.POINTER(wintypes.DWORD),ctypes.POINTER(wintypes.DWORD)]
    enum.restype=wintypes.DWORD
    api.NetApiBufferFree.argtypes=[ctypes.c_void_p];api.NetApiBufferFree.restype=wintypes.DWORD
    resume=wintypes.DWORD();names=[]
    while True:
        buffer=ctypes.c_void_p();read=wintypes.DWORD();total=wintypes.DWORD()
        code=enum(server,1,ctypes.byref(buffer),0xffffffff,ctypes.byref(read),ctypes.byref(total),ctypes.byref(resume))
        try:
            if code not in {0,234}:raise OSError(f'无法读取 NAS 共享列表（Windows 错误 {code}），请先在资源管理器访问该 NAS 并登录')
            rows=ctypes.cast(buffer,ctypes.POINTER(Share))
            names.extend(rows[i].name for i in range(read.value) if rows[i].type & 0xffff == 0 and not rows[i].name.endswith('$'))
        finally:
            if buffer:api.NetApiBufferFree(buffer)
        if code==0:break
    return sorted(set(names),key=str.casefold)


def folders(entry, path=''):
    entry=normalize(entry);path=normalize(path or entry)
    if not (path.casefold()==entry.casefold() or path.casefold().startswith(entry.casefold()+'\\')):
        raise ValueError('请选择配置的 NAS 入口下的目录')
    server_only=len(path[2:].split('\\'))==1
    if server_only:
        children=[{'name':name,'path':path+'\\'+name} for name in shares(path)]
    else:
        with os.scandir(path) as iterator:
            children=sorted([{'name':p.name,'path':ntpath.join(path,p.name)} for p in iterator if p.is_dir(follow_symlinks=False) and not p.is_symlink()],key=lambda p:p['name'].casefold())
    parent='\\\\'+'\\'.join(path[2:].split('\\')[:-1])
    return {'path':path,'parent':None if path.casefold()==entry.casefold() else parent,'selectable':not server_only,'folders':children}
