// 變聲裊器.exe：雙擊打開程式。不開黑色主控台，用 runtime\pythonw.exe 執行 main.py。
// 只開一份、視窗、錯誤對話框都在 main.py / app\desktop.py 裡處理。
// 啟動小視窗：解壓後第一次打開要十幾秒（防毒軟體第一次掃描新檔案）才會出現介面，這段時間先顯示「正在啟動」，
// 等到介面視窗出現、程式跳出對話框（出錯）、或程式結束就關掉。已經開著時不顯示（main.py 只會把原本的視窗拉到前面）。
// 建置：scripts\build_launcher.ps1（用 Windows 內建的 .NET Framework csc.exe，不用另外裝工具）
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("變聲裊器")]
[assembly: AssemblyProduct("變聲裊器")]
[assembly: AssemblyDescription("變聲裊器")]
[assembly: AssemblyVersion("1.1.0.0")]
[assembly: AssemblyFileVersion("1.1.0.0")]

static class Launcher
{
    public const string Name = "變聲裊器";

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
        bool already = Win.AppWindowOpen();
        var cmd = new StringBuilder("-X utf8 main.py");
        foreach (string a in args) cmd.Append(" \"").Append(a.Replace("\"", "\\\"")).Append('"');
        var psi = new ProcessStartInfo(py, cmd.ToString());
        psi.WorkingDirectory = dir;
        psi.UseShellExecute = false;
        Process proc;
        try
        {
            proc = Process.Start(psi);
        }
        catch (Exception e)
        {
            MessageBox.Show("沒辦法啟動（" + e.Message + "）。\n\n可能被防毒軟體擋住了，請把這個資料夾加進防毒軟體的例外清單。",
                Name, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        if (already || proc == null) return 0;
        try
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new Splash(proc));
        }
        catch (Exception)
        {
            // 啟動小視窗只是給人看的，出錯也不影響程式本身
        }
        return 0;
    }
}

// 「正在啟動」小視窗
class Splash : Form
{
    const int TimeoutSec = 180;
    readonly Process proc;
    readonly DateTime started = DateTime.Now;
    readonly Label sub;
    readonly Timer timer;

    public Splash(Process proc)
    {
        this.proc = proc;
        Text = Launcher.Name;
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.CenterScreen;
        ShowInTaskbar = true;
        BackColor = Color.FromArgb(0xFA, 0xFA, 0xFA);
        ClientSize = new Size(380, 128);
        Font = new Font("Microsoft JhengHei UI", 9.75f);
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch (Exception) { }

        var pic = new PictureBox();
        pic.SizeMode = PictureBoxSizeMode.Zoom;
        pic.Bounds = new Rectangle(24, 26, 48, 48);
        try { pic.Image = new Icon(Icon, 48, 48).ToBitmap(); } catch (Exception) { }

        var title = new Label();
        title.Text = Launcher.Name;
        title.Font = new Font("Microsoft JhengHei UI", 14f, FontStyle.Bold);
        title.ForeColor = Color.FromArgb(0x1F, 0x1F, 0x1F);
        title.AutoSize = true;
        title.Location = new Point(86, 24);

        sub = new Label();
        sub.Text = "正在啟動…";
        sub.ForeColor = Color.FromArgb(0x5F, 0x63, 0x68);
        sub.AutoSize = false;
        sub.Bounds = new Rectangle(88, 56, 272, 40);

        var bar = new ProgressBar();
        bar.Style = ProgressBarStyle.Marquee;
        bar.MarqueeAnimationSpeed = 30;
        bar.Bounds = new Rectangle(24, 100, 332, 6);

        Controls.AddRange(new Control[] { pic, title, sub, bar });

        timer = new Timer();
        timer.Interval = 250;
        timer.Tick += Tick;
        timer.Start();
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        base.OnPaint(e);
        using (var pen = new Pen(Color.FromArgb(0xDA, 0xDC, 0xE0)))
            e.Graphics.DrawRectangle(pen, 0, 0, ClientSize.Width - 1, ClientSize.Height - 1);
    }

    void Tick(object sender, EventArgs e)
    {
        double secs = (DateTime.Now - started).TotalSeconds;
        bool exited;
        try { exited = proc.HasExited; } catch (Exception) { exited = true; }
        if (exited || secs > TimeoutSec || Win.AppWindowOpen() || Win.HasVisibleWindow(proc.Id))
        {
            timer.Stop();
            Close();
            return;
        }
        if (secs > 8)
            sub.Text = "正在啟動…（" + (int)secs + " 秒）\n第一次打開比較久，防毒軟體會先檢查新的檔案";
    }
}

static class Win
{
    delegate bool EnumProc(IntPtr hwnd, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc cb, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr hwnd, StringBuilder s, int n);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hwnd, StringBuilder s, int n);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);

    // 介面視窗：跟 app\desktop.py 的 find_windows() 同一個條件（標題是程式名稱、Edge 的視窗類別）
    public static bool AppWindowOpen()
    {
        bool found = false;
        EnumWindows((h, l) =>
        {
            if (!IsWindowVisible(h)) return true;
            var t = new StringBuilder(256);
            GetWindowText(h, t, t.Capacity);
            if (t.ToString() != Launcher.Name) return true;
            var c = new StringBuilder(256);
            GetClassName(h, c, c.Capacity);
            if (c.ToString() == "Chrome_WidgetWin_1") { found = true; return false; }
            return true;
        }, IntPtr.Zero);
        return found;
    }

    // 程式自己跳出的視窗（出錯的對話框）
    public static bool HasVisibleWindow(int pid)
    {
        bool found = false;
        EnumWindows((h, l) =>
        {
            uint p;
            GetWindowThreadProcessId(h, out p);
            if (p == (uint)pid && IsWindowVisible(h)) { found = true; return false; }
            return true;
        }, IntPtr.Zero);
        return found;
    }
}
