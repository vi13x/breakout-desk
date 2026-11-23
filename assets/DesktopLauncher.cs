using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class DesktopLauncher
{
    [STAThread]
    private static void Main()
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        string python = Path.Combine(root, ".venv", "Scripts", "pythonw.exe");
        if (!File.Exists(python))
        {
            string parent = Directory.GetParent(root.TrimEnd(Path.DirectorySeparatorChar)).Parent.FullName;
            python = Path.Combine(parent, "work", ".venv", "Scripts", "pythonw.exe");
        }
        if (!File.Exists(python)) python = "pythonw.exe";
        try
        {
            Process.Start(new ProcessStartInfo {
                FileName = python,
                Arguments = "\"" + Path.Combine(root, "launch_desktop.pyw") + "\"",
                WorkingDirectory = root,
                UseShellExecute = false,
                CreateNoWindow = true,
                WindowStyle = ProcessWindowStyle.Hidden
            });
        }
        catch
        {
            MessageBox.Show("Не удалось запустить Breakout Desk. Проверьте установку Python и зависимости проекта.",
                            "Breakout Desk", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }
}
