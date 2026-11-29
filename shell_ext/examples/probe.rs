//! Проверка собранной DLL без регистрации в Windows: загружает её как COM-сервер,
//! раскрывает подменю и нажимает команды. Запуск: `probe <contextai_shell.dll>`.
//!
//! Роль ContextAI.exe играет копия этой же программы: если задана переменная
//! CONTEXTAI_PROBE_OUT, она записывает свои аргументы в эту папку и выходит.
#![allow(non_snake_case)]

use contextai_shell::CLSID_CONTEXTAI_MENU;
use std::ffi::c_void;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};
use windows::core::{implement, s, IUnknown, Interface, Result, GUID, HRESULT, HSTRING};
use windows::Win32::Foundation::{E_NOINTERFACE, E_NOTIMPL, POINT};
use windows::Win32::System::Com::{
    CoInitializeEx, CoTaskMemFree, IClassFactory, IServiceProvider, IServiceProvider_Impl,
    COINIT_APARTMENTTHREADED,
};
use windows::Win32::System::LibraryLoader::{GetProcAddress, LoadLibraryW};
use windows::Win32::System::Ole::IObjectWithSite;
use windows::Win32::UI::Shell::Common::ITEMIDLIST;
use windows::Win32::UI::Shell::{
    IExplorerCommand, IFolderView, IFolderView_Impl, IShellItem, IShellItemArray,
    SHCreateItemFromParsingName, SHCreateShellItemArrayFromIDLists, SHParseDisplayName,
    ECF_HASSUBCOMMANDS, ECS_ENABLED, ECS_HIDDEN, _SVGIO,
};

/// Подделка окна Проводника: умеет только сообщить открытую папку.
#[implement(IServiceProvider, IFolderView)]
struct FakeView(PathBuf);

impl IServiceProvider_Impl for FakeView_Impl {
    fn QueryService(&self, service: *const GUID, riid: *const GUID, out: *mut *mut c_void) -> Result<()> {
        unsafe {
            if *service != IFolderView::IID {
                return Err(E_NOINTERFACE.into());
            }
            let view: IFolderView = FakeView(self.0.clone()).into();
            view.query(riid, out).ok()
        }
    }
}

impl IFolderView_Impl for FakeView_Impl {
    fn GetFolder(&self, riid: *const GUID, out: *mut *mut c_void) -> Result<()> {
        unsafe {
            let item: IShellItem = SHCreateItemFromParsingName(&HSTRING::from(self.0.as_os_str()), None)?;
            item.query(riid, out).ok()
        }
    }
    fn GetCurrentViewMode(&self) -> Result<u32> { Err(E_NOTIMPL.into()) }
    fn SetCurrentViewMode(&self, _: u32) -> Result<()> { Err(E_NOTIMPL.into()) }
    fn Item(&self, _: i32) -> Result<*mut ITEMIDLIST> { Err(E_NOTIMPL.into()) }
    fn ItemCount(&self, _: &_SVGIO) -> Result<i32> { Err(E_NOTIMPL.into()) }
    fn Items(&self, _: &_SVGIO, _: *const GUID, _: *mut *mut c_void) -> Result<()> { Err(E_NOTIMPL.into()) }
    fn GetSelectionMarkedItem(&self) -> Result<i32> { Err(E_NOTIMPL.into()) }
    fn GetFocusedItem(&self) -> Result<i32> { Err(E_NOTIMPL.into()) }
    fn GetItemPosition(&self, _: *const ITEMIDLIST) -> Result<POINT> { Err(E_NOTIMPL.into()) }
    fn GetSpacing(&self, _: *mut POINT) -> Result<()> { Err(E_NOTIMPL.into()) }
    fn GetDefaultSpacing(&self) -> Result<POINT> { Err(E_NOTIMPL.into()) }
    fn GetAutoArrange(&self) -> Result<()> { Err(E_NOTIMPL.into()) }
    fn SelectItem(&self, _: i32, _: u32) -> Result<()> { Err(E_NOTIMPL.into()) }
    fn SelectAndPositionItems(&self, _: u32, _: *const *const ITEMIDLIST, _: *const POINT, _: u32) -> Result<()> {
        Err(E_NOTIMPL.into())
    }
}

type GetClassObject =
    unsafe extern "system" fn(*const GUID, *const GUID, *mut *mut c_void) -> HRESULT;

fn items(paths: &[PathBuf]) -> Result<IShellItemArray> {
    unsafe {
        let mut ids: Vec<*const ITEMIDLIST> = Vec::new();
        for path in paths {
            let mut id = std::ptr::null_mut();
            SHParseDisplayName(&HSTRING::from(path.as_os_str()), None, &mut id, 0, None)?;
            ids.push(id);
        }
        let array = SHCreateShellItemArrayFromIDLists(&ids);
        for id in ids {
            CoTaskMemFree(Some(id as *const c_void));
        }
        array
    }
}

fn title(command: &IExplorerCommand) -> String {
    unsafe {
        let text = command.GetTitle(None).unwrap();
        let result = text.to_string().unwrap();
        CoTaskMemFree(Some(text.0 as *const c_void));
        result
    }
}

fn sub_commands(root: &IExplorerCommand) -> Vec<IExplorerCommand> {
    unsafe {
        let list = root.EnumSubCommands().unwrap();
        let mut result = Vec::new();
        loop {
            let mut one = [None];
            let mut fetched = 0;
            let _ = list.Next(&mut one, Some(&mut fetched));
            match one[0].take() {
                Some(command) if fetched == 1 => result.push(command),
                _ => return result,
            }
        }
    }
}

/// Ждём, пока «ContextAI» запишет свои аргументы, и возвращаем их.
fn wait_args(out: &Path) -> Vec<String> {
    let deadline = Instant::now() + Duration::from_secs(10);
    let file = out.join("args.txt");
    while Instant::now() < deadline {
        if let Ok(text) = fs::read_to_string(&file) {
            let _ = fs::remove_file(&file);
            return text.lines().map(str::to_string).collect();
        }
        std::thread::sleep(Duration::from_millis(30));
    }
    panic!("ContextAI не запустился");
}

fn main() {
    if let Some(out) = std::env::var_os("CONTEXTAI_PROBE_OUT") {
        let out = PathBuf::from(out);
        let args: Vec<String> = std::env::args().skip(1).collect();
        fs::write(out.join("args.tmp"), args.join("\n")).unwrap();
        fs::rename(out.join("args.tmp"), out.join("args.txt")).unwrap();
        return;
    }

    let dll = PathBuf::from(std::env::args().nth(1).expect("путь к DLL"));
    let base = std::env::temp_dir().join(format!("ctxai probe {}", std::process::id()));
    let shell = base.join("shell");
    let data = base.join("Папка с пробелами");
    fs::create_dir_all(shell.join("v1")).unwrap();
    fs::create_dir_all(&data).unwrap();
    let (a, b) = (data.join("файл 1.txt"), data.join("b.txt"));
    fs::write(&a, "a").unwrap();
    fs::write(&b, "b").unwrap();
    let exe = base.join("ContextAI.exe");
    fs::copy(std::env::current_exe().unwrap(), &exe).unwrap();
    let copy = shell.join("v1").join("contextai_shell.dll");
    fs::copy(&dll, &copy).unwrap();
    std::env::set_var("CONTEXTAI_PROBE_OUT", &base);

    let write_menu = |actions: serde_json::Value| {
        let menu = serde_json::json!({"exe": exe, "icon": null, "actions": actions});
        fs::write(shell.join("menu.json"), menu.to_string()).unwrap();
    };

    unsafe {
        CoInitializeEx(None, COINIT_APARTMENTTHREADED).unwrap();
        let module = LoadLibraryW(&HSTRING::from(copy.as_os_str())).unwrap();
        let get: GetClassObject =
            std::mem::transmute(GetProcAddress(module, s!("DllGetClassObject")).unwrap());
        assert!(GetProcAddress(module, s!("DllCanUnloadNow")).is_some());

        let mut raw = std::ptr::null_mut();
        assert!(get(&GUID::zeroed(), &IClassFactory::IID, &mut raw).is_err());
        get(&CLSID_CONTEXTAI_MENU, &IClassFactory::IID, &mut raw).unwrap();
        let factory = IClassFactory::from_raw(raw);
        let root: IExplorerCommand = factory.CreateInstance(None).unwrap();

        assert_eq!(root.GetState(None, true).unwrap(), ECS_HIDDEN.0 as u32);
        println!("OK  без menu.json пункт скрыт");

        write_menu(serde_json::json!([
            {"id": "annotate", "name": "Аннотация к файлам"},
            {"id": "ask", "name": "Открыть в ContextAI…"}
        ]));
        assert_eq!(root.GetState(None, true).unwrap(), ECS_ENABLED.0 as u32);
        assert_eq!(root.GetFlags().unwrap(), ECF_HASSUBCOMMANDS.0 as u32);
        assert_eq!(title(&root), "ContextAI");
        let subs = sub_commands(&root);
        let names: Vec<String> = subs.iter().map(title).collect();
        assert_eq!(names, ["Аннотация к файлам", "Открыть в ContextAI…"]);
        println!("OK  подменю: {names:?}");

        let expect = |paths: &[&Path]| -> Vec<String> {
            paths.iter().map(|p| p.to_string_lossy().into_owned()).collect()
        };
        let both = items(&[a.clone(), b.clone()]).unwrap();
        subs[0].Invoke(&both, None).unwrap();
        let args = wait_args(&base);
        assert_eq!(args[..2], ["--run", "annotate"]);
        let (mut got, mut want) = (args[2..].to_vec(), expect(&[&a, &b]));
        got.sort();
        want.sort();
        assert_eq!(got, want);
        println!("OK  два файла — один запуск: {args:?}");

        subs[1].Invoke(&items(&[data.clone()]).unwrap(), None).unwrap();
        assert_eq!(wait_args(&base), expect(&[&data]));
        println!("OK  папка, «Открыть в ContextAI…»");

        let drive = PathBuf::from(r"C:\");
        subs[0].Invoke(&items(&[drive.clone()]).unwrap(), None).unwrap();
        assert_eq!(wait_args(&base)[2..], expect(&[&drive]));
        println!("OK  корень диска C:\\ без потери кавычки");

        // Фон папки: выделения нет, путь даёт окно Проводника (site корня).
        let view: IUnknown = FakeView(data.clone()).into();
        root.cast::<IObjectWithSite>().unwrap().SetSite(&view).unwrap();
        let subs = sub_commands(&root);
        root.cast::<IObjectWithSite>().unwrap().SetSite(None).unwrap();
        subs[0].Invoke(None, None).unwrap();
        assert_eq!(wait_args(&base)[2..], expect(&[&data]));
        println!("OK  фон папки");

        write_menu(serde_json::json!([{"id": "summary", "name": "Кратко опиши"}]));
        let names: Vec<String> = sub_commands(&root).iter().map(title).collect();
        assert_eq!(names, ["Кратко опиши"]);
        println!("OK  новые команды видны сразу: {names:?}");
    }
    println!("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ");
    let _ = fs::remove_dir_all(&base); // загруженная DLL может остаться до выхода
}
