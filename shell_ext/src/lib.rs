//! Подменю «ContextAI» для главного меню ПКМ Windows 11.
//!
//! Windows загружает DLL в отдельный процесс (dllhost), а не в Проводник.
//! Команды читаются из `menu.json` в папке над DLL при каждом открытии меню,
//! поэтому изменения в настройках ContextAI видны без переустановки.
#![allow(non_snake_case)]

pub mod menu;

use menu::{Action, Menu};
use std::cell::{Cell, RefCell};
use std::ffi::c_void;
use std::os::windows::ffi::OsStringExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicIsize, Ordering};
use windows::core::{implement, w, Error, IUnknown, Interface, Result, GUID, HRESULT, HSTRING, PCWSTR, PWSTR};
use windows::Win32::Foundation::{
    CloseHandle, BOOL, CLASS_E_CLASSNOTAVAILABLE, CLASS_E_NOAGGREGATION, ERROR_ELEVATION_REQUIRED,
    E_FAIL, E_NOTIMPL, E_POINTER, HMODULE, S_FALSE, S_OK,
};
use windows::Win32::System::Com::{
    CoTaskMemFree, IBindCtx, IClassFactory, IClassFactory_Impl, IServiceProvider,
};
use windows::Win32::System::LibraryLoader::{
    GetModuleFileNameW, GetModuleHandleExW, GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
    GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
};
use windows::Win32::System::Ole::{IObjectWithSite, IObjectWithSite_Impl};
use windows::Win32::System::Threading::{
    CreateProcessW, DeleteProcThreadAttributeList, InitializeProcThreadAttributeList,
    UpdateProcThreadAttribute, EXTENDED_STARTUPINFO_PRESENT, LPPROC_THREAD_ATTRIBUTE_LIST,
    PROCESS_INFORMATION, PROC_THREAD_ATTRIBUTE_DESKTOP_APP_POLICY, STARTUPINFOEXW, STARTUPINFOW,
};
use windows::Win32::UI::Shell::{
    IEnumExplorerCommand, IEnumExplorerCommand_Impl, IExplorerCommand, IExplorerCommand_Impl,
    IFolderView, IShellItem, IShellItemArray, SHStrDupW, ShellExecuteW, ECF_DEFAULT,
    ECF_HASSUBCOMMANDS, ECS_ENABLED, ECS_HIDDEN, SIGDN_FILESYSPATH,
};
use windows::Win32::UI::WindowsAndMessaging::{AllowSetForegroundWindow, SW_SHOWNORMAL};

/// Совпадает с Clsid в win11_menu/AppxManifest.xml.
pub const CLSID_CONTEXTAI_MENU: GUID = GUID::from_u128(0x7c1e5b0a_3d94_4b1f_9a57_6e2c8f41d0b3);

/// PROCESS_CREATION_DESKTOP_APP_BREAKAWAY_OVERRIDE (WinBase.h): запустить
/// процесс вне пакета, чтобы ContextAI видел обычные папки настроек.
const BREAKAWAY_OVERRIDE: u32 = 0x04;

// ─── Счётчик живых объектов для DllCanUnloadNow ─────────────────────────────

static LIVE: AtomicIsize = AtomicIsize::new(0);

struct Live;

impl Live {
    fn new() -> Self {
        LIVE.fetch_add(1, Ordering::SeqCst);
        Live
    }
}

impl Drop for Live {
    fn drop(&mut self) {
        LIVE.fetch_sub(1, Ordering::SeqCst);
    }
}

// ─── Вспомогательное ────────────────────────────────────────────────────────

/// `…\shell\<версия>\contextai_shell.dll` → `…\shell\menu.json`
fn menu_file() -> Option<PathBuf> {
    let mut module = HMODULE::default();
    let mut buffer = vec![0u16; 32_768];
    let len = unsafe {
        GetModuleHandleExW(
            GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
            PCWSTR(menu_file as *const () as *const u16),
            &mut module,
        )
        .ok()?;
        GetModuleFileNameW(module, &mut buffer) as usize
    };
    if len == 0 || len >= buffer.len() {
        return None;
    }
    let dll = PathBuf::from(std::ffi::OsString::from_wide(&buffer[..len]));
    Some(dll.parent()?.parent()?.join("menu.json"))
}

fn load_menu() -> Option<Menu> {
    menu::load(&menu_file()?)
}

fn com_string(text: &str) -> Result<PWSTR> {
    unsafe { SHStrDupW(&HSTRING::from(text)) }
}

fn item_path(item: &IShellItem) -> Option<String> {
    unsafe {
        let name = item.GetDisplayName(SIGDN_FILESYSPATH).ok()?;
        let path = name.to_string().ok();
        CoTaskMemFree(Some(name.0 as *const c_void));
        path.filter(|p| !p.is_empty())
    }
}

fn selected_paths(items: Option<&IShellItemArray>) -> Vec<String> {
    let Some(items) = items else {
        return Vec::new();
    };
    unsafe {
        let count = items.GetCount().unwrap_or(0);
        (0..count)
            .filter_map(|i| items.GetItemAt(i).ok())
            .filter_map(|item| item_path(&item))
            .collect()
    }
}

/// Папка, по фону которой щёлкнули: выделения нет, спрашиваем само окно Проводника.
fn view_folder(site: &IUnknown) -> Option<String> {
    unsafe {
        let provider: IServiceProvider = site.cast().ok()?;
        // SID_SFolderView == IID_IFolderView (ShObjIdl_core.h)
        let view: IFolderView = provider.QueryService(&IFolderView::IID).ok()?;
        let folder: IShellItem = view.GetFolder().ok()?;
        item_path(&folder)
    }
}

// ─── Запуск ContextAI ───────────────────────────────────────────────────────

fn create_process(exe: &Path, params: &str, breakaway: bool) -> Result<u32> {
    let exe_w = HSTRING::from(exe.as_os_str());
    let dir_w = HSTRING::from(exe.parent().unwrap_or(exe).as_os_str());
    let mut line: Vec<u16> = format!("{} {}", menu::quote(&exe.to_string_lossy()), params)
        .trim_end()
        .encode_utf16()
        .chain(Some(0))
        .collect();
    let mut info = PROCESS_INFORMATION::default();
    unsafe {
        if breakaway {
            let mut size = 0usize;
            // Первый вызов только сообщает нужный размер и «ошибается» намеренно.
            let _ = InitializeProcThreadAttributeList(
                LPPROC_THREAD_ATTRIBUTE_LIST::default(),
                1,
                0,
                &mut size,
            );
            let mut storage = vec![0usize; size.div_ceil(std::mem::size_of::<usize>()).max(1)];
            let list = LPPROC_THREAD_ATTRIBUTE_LIST(storage.as_mut_ptr() as *mut c_void);
            InitializeProcThreadAttributeList(list, 1, 0, &mut size)?;
            let policy = BREAKAWAY_OVERRIDE;
            let result = UpdateProcThreadAttribute(
                list,
                0,
                PROC_THREAD_ATTRIBUTE_DESKTOP_APP_POLICY as usize,
                Some(&policy as *const u32 as *const c_void),
                std::mem::size_of::<u32>(),
                None,
                None,
            )
            .and_then(|_| {
                let startup = STARTUPINFOEXW {
                    StartupInfo: STARTUPINFOW {
                        cb: std::mem::size_of::<STARTUPINFOEXW>() as u32,
                        ..Default::default()
                    },
                    lpAttributeList: list,
                };
                CreateProcessW(
                    &exe_w,
                    PWSTR(line.as_mut_ptr()),
                    None,
                    None,
                    false,
                    EXTENDED_STARTUPINFO_PRESENT,
                    None,
                    &dir_w,
                    &startup.StartupInfo,
                    &mut info,
                )
            });
            DeleteProcThreadAttributeList(list);
            result?;
        } else {
            let startup = STARTUPINFOW {
                cb: std::mem::size_of::<STARTUPINFOW>() as u32,
                ..Default::default()
            };
            CreateProcessW(
                &exe_w,
                PWSTR(line.as_mut_ptr()),
                None,
                None,
                false,
                Default::default(),
                None,
                &dir_w,
                &startup,
                &mut info,
            )?;
        }
        // Иначе окно ContextAI может открыться позади Проводника.
        let _ = AllowSetForegroundWindow(info.dwProcessId);
        let _ = CloseHandle(info.hThread);
        let _ = CloseHandle(info.hProcess);
    }
    Ok(info.dwProcessId)
}

fn start(exe: &Path, params: &str) -> Result<()> {
    let elevation = HRESULT::from_win32(ERROR_ELEVATION_REQUIRED.0);
    let result = create_process(exe, params, true).or_else(|e| {
        if e.code() == elevation {
            Err(e)
        } else {
            create_process(exe, params, false)
        }
    });
    match result {
        Ok(_) => Ok(()),
        // У exe стоит «Запускать от имени администратора»: UAC покажет только ShellExecute.
        Err(e) if e.code() == elevation => unsafe {
            let code = ShellExecuteW(
                None,
                w!("open"),
                &HSTRING::from(exe.as_os_str()),
                &HSTRING::from(params),
                &HSTRING::from(exe.parent().unwrap_or(exe).as_os_str()),
                SW_SHOWNORMAL,
            );
            if code.0 as isize > 32 {
                Ok(())
            } else {
                Err(Error::from(E_FAIL))
            }
        },
        Err(e) => Err(e),
    }
}

// ─── Команда внутри подменю ─────────────────────────────────────────────────

#[implement(IExplorerCommand, IObjectWithSite)]
struct SubCommand {
    action: Action,
    exe: PathBuf,
    site: RefCell<Option<IUnknown>>,
    _live: Live,
}

impl IExplorerCommand_Impl for SubCommand_Impl {
    fn GetTitle(&self, _items: Option<&IShellItemArray>) -> Result<PWSTR> {
        com_string(&self.action.name)
    }
    fn GetIcon(&self, _items: Option<&IShellItemArray>) -> Result<PWSTR> {
        Err(E_NOTIMPL.into())
    }
    fn GetToolTip(&self, _items: Option<&IShellItemArray>) -> Result<PWSTR> {
        Err(E_NOTIMPL.into())
    }
    fn GetCanonicalName(&self) -> Result<GUID> {
        Ok(GUID::zeroed())
    }
    fn GetState(&self, _items: Option<&IShellItemArray>, _slow: BOOL) -> Result<u32> {
        Ok(ECS_ENABLED.0 as u32)
    }
    fn Invoke(&self, items: Option<&IShellItemArray>, _ctx: Option<&IBindCtx>) -> Result<()> {
        let mut paths = selected_paths(items);
        if paths.is_empty() {
            let site = self.site.borrow().clone();
            paths.extend(site.as_ref().and_then(view_folder));
        }
        for params in menu::parameter_lines(&self.exe, &self.action.id, &paths) {
            start(&self.exe, &params)?;
        }
        Ok(())
    }
    fn GetFlags(&self) -> Result<u32> {
        Ok(ECF_DEFAULT.0 as u32)
    }
    fn EnumSubCommands(&self) -> Result<IEnumExplorerCommand> {
        Err(E_NOTIMPL.into())
    }
}

impl IObjectWithSite_Impl for SubCommand_Impl {
    fn SetSite(&self, site: Option<&IUnknown>) -> Result<()> {
        self.site.replace(site.cloned());
        Ok(())
    }
    fn GetSite(&self, riid: *const GUID, out: *mut *mut c_void) -> Result<()> {
        get_site(&self.site, riid, out)
    }
}

fn get_site(
    site: &RefCell<Option<IUnknown>>,
    riid: *const GUID,
    out: *mut *mut c_void,
) -> Result<()> {
    if riid.is_null() || out.is_null() {
        return Err(E_POINTER.into());
    }
    unsafe {
        *out = std::ptr::null_mut();
        match site.borrow().as_ref() {
            Some(site) => site.query(riid, out).ok(),
            None => Err(E_FAIL.into()),
        }
    }
}

// ─── Перечисление подменю ───────────────────────────────────────────────────

#[implement(IEnumExplorerCommand)]
struct CommandList {
    commands: Vec<IExplorerCommand>,
    position: Cell<usize>,
    _live: Live,
}

impl IEnumExplorerCommand_Impl for CommandList_Impl {
    fn Next(&self, count: u32, out: *mut Option<IExplorerCommand>, fetched: *mut u32) -> HRESULT {
        if out.is_null() || (fetched.is_null() && count != 1) {
            return E_POINTER;
        }
        let start = self.position.get();
        let taken = (count as usize).min(self.commands.len() - start);
        unsafe {
            for i in 0..taken {
                out.add(i).write(Some(self.commands[start + i].clone()));
            }
            if !fetched.is_null() {
                *fetched = taken as u32;
            }
        }
        self.position.set(start + taken);
        if taken == count as usize {
            S_OK
        } else {
            S_FALSE
        }
    }
    fn Skip(&self, count: u32) -> Result<()> {
        let next = self.position.get().saturating_add(count as usize);
        self.position.set(next.min(self.commands.len()));
        Ok(())
    }
    fn Reset(&self) -> Result<()> {
        self.position.set(0);
        Ok(())
    }
    fn Clone(&self) -> Result<IEnumExplorerCommand> {
        Ok(CommandList {
            commands: self.commands.clone(),
            position: Cell::new(self.position.get()),
            _live: Live::new(),
        }
        .into())
    }
}

// ─── Корневой пункт «ContextAI ▸» ───────────────────────────────────────────

#[implement(IExplorerCommand, IObjectWithSite)]
struct RootCommand {
    site: RefCell<Option<IUnknown>>,
    _live: Live,
}

impl IExplorerCommand_Impl for RootCommand_Impl {
    fn GetTitle(&self, _items: Option<&IShellItemArray>) -> Result<PWSTR> {
        com_string("ContextAI")
    }
    fn GetIcon(&self, _items: Option<&IShellItemArray>) -> Result<PWSTR> {
        match load_menu().and_then(|m| m.icon).filter(|p| p.is_file()) {
            Some(icon) => com_string(&icon.to_string_lossy()),
            None => Err(E_NOTIMPL.into()),
        }
    }
    fn GetToolTip(&self, _items: Option<&IShellItemArray>) -> Result<PWSTR> {
        Err(E_NOTIMPL.into())
    }
    fn GetCanonicalName(&self) -> Result<GUID> {
        Ok(CLSID_CONTEXTAI_MENU)
    }
    fn GetState(&self, _items: Option<&IShellItemArray>, _slow: BOOL) -> Result<u32> {
        // Программу удалили или список команд повреждён — пункт не показываем.
        let state = if load_menu().is_some() {
            ECS_ENABLED
        } else {
            ECS_HIDDEN
        };
        Ok(state.0 as u32)
    }
    fn Invoke(&self, _items: Option<&IShellItemArray>, _ctx: Option<&IBindCtx>) -> Result<()> {
        Err(E_NOTIMPL.into()) // корень только раскрывает подменю
    }
    fn GetFlags(&self) -> Result<u32> {
        Ok(ECF_HASSUBCOMMANDS.0 as u32)
    }
    fn EnumSubCommands(&self) -> Result<IEnumExplorerCommand> {
        let menu = load_menu().ok_or_else(|| Error::from(E_FAIL))?;
        let site = self.site.borrow().clone();
        let commands = menu
            .actions
            .into_iter()
            .map(|action| {
                SubCommand {
                    action,
                    exe: menu.exe.clone(),
                    site: RefCell::new(site.clone()),
                    _live: Live::new(),
                }
                .into()
            })
            .collect();
        Ok(CommandList {
            commands,
            position: Cell::new(0),
            _live: Live::new(),
        }
        .into())
    }
}

impl IObjectWithSite_Impl for RootCommand_Impl {
    fn SetSite(&self, site: Option<&IUnknown>) -> Result<()> {
        self.site.replace(site.cloned());
        Ok(())
    }
    fn GetSite(&self, riid: *const GUID, out: *mut *mut c_void) -> Result<()> {
        get_site(&self.site, riid, out)
    }
}

// ─── Фабрика классов и экспорт DLL ──────────────────────────────────────────

#[implement(IClassFactory)]
struct Factory {
    _live: Live,
}

impl IClassFactory_Impl for Factory_Impl {
    fn CreateInstance(
        &self,
        outer: Option<&IUnknown>,
        riid: *const GUID,
        out: *mut *mut c_void,
    ) -> Result<()> {
        if riid.is_null() || out.is_null() {
            return Err(E_POINTER.into());
        }
        unsafe { *out = std::ptr::null_mut() };
        if outer.is_some() {
            return Err(CLASS_E_NOAGGREGATION.into());
        }
        let root: IUnknown = RootCommand {
            site: RefCell::new(None),
            _live: Live::new(),
        }
        .into();
        unsafe { root.query(riid, out).ok() }
    }
    fn LockServer(&self, lock: BOOL) -> Result<()> {
        LIVE.fetch_add(if lock.as_bool() { 1 } else { -1 }, Ordering::SeqCst);
        Ok(())
    }
}

/// # Safety
/// Вызывается COM с корректными указателями; нулевые проверяются.
#[no_mangle]
pub unsafe extern "system" fn DllGetClassObject(
    clsid: *const GUID,
    riid: *const GUID,
    out: *mut *mut c_void,
) -> HRESULT {
    if clsid.is_null() || riid.is_null() || out.is_null() {
        return E_POINTER;
    }
    *out = std::ptr::null_mut();
    if *clsid != CLSID_CONTEXTAI_MENU {
        return CLASS_E_CLASSNOTAVAILABLE;
    }
    let factory: IUnknown = Factory { _live: Live::new() }.into();
    factory.query(riid, out)
}

#[no_mangle]
pub extern "system" fn DllCanUnloadNow() -> HRESULT {
    if LIVE.load(Ordering::SeqCst) == 0 {
        S_OK
    } else {
        S_FALSE
    }
}
