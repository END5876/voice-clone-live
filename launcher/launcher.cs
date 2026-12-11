// 變聲裊器.exe：雙擊打開程式。不開黑色主控台，用 runtime\pythonw.exe 執行 main.py 就結束。
// 只開一份、視窗、系統匣圖示、錯誤對話框都在 main.py / app\desktop.py 裡處理。
// 建置：scripts\build_launcher.ps1（用 Windows 內建的 .NET Framework csc.exe，不用另外裝工具）
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("變聲裊器")]
[assembly: AssemblyProduct("變聲裊器")]
[assembly: AssemblyDescription("變聲裊器")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

static class Launcher
{
    const string Name = "變聲裊器";

    [STAThread]
    static int Main(string[] args)
    {
        string dir = AppDomain.CurrentDomain.BaseDirectory;
        string py = Path.Combine(dir, @"runtime\pythonw.exe");
        if (!File.Exists(py)) py = Path.Combine(dir, @".venv\Scripts\pythonw.exe");   // 開發用
        if (!File.Exists(py) || !File.Exists(Path.Combine(dir, "main.py")))
        {
            MessageBox.Show("這個資料夾不完整，找不到 runtime 資料夾或 main.py。\n\n請把收到的壓縮檔整包重新解壓一次，再雙擊「" + Name + "」。",
                Name, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        var cmd = new StringBuilder("-X utf8 main.py");
        foreach (string a in args) cmd.Append(" \"").Append(a.Replace("\"", "\\\"")).Append('"');
        var psi = new ProcessStartInfo(py, cmd.ToString());
        psi.WorkingDirectory = dir;
        psi.UseShellExecute = false;
        try
        {
            Process.Start(psi);
        }
        catch (Exception e)
        {
            MessageBox.Show("沒辦法啟動（" + e.Message + "）。\n\n可能被防毒軟體擋住了，請把這個資料夾加進防毒軟體的例外清單。",
                Name, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        return 0;
    }
}
