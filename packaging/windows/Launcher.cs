using System;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

internal static class Launcher
{
    [STAThread]
    private static int Main()
    {
        var home = Path.GetFullPath(AppDomain.CurrentDomain.BaseDirectory);
        using (var hash = SHA256.Create())
        using (var launch = new Mutex(false, @"Local\PIA-Start-" +
            Convert.ToBase64String(hash.ComputeHash(Encoding.UTF8.GetBytes(home.ToUpperInvariant()))).Replace('/', '_')))
        {
            try
            {
                if (!launch.WaitOne(0))
                    return 0;
            }
            catch (AbandonedMutexException)
            {
                // A tentativa anterior encerrou antes de liberar a trava.
            }

            try
            {
                Start(home);
                return 0;
            }
            catch (Exception failure)
            {
                var logDir = Path.Combine(home, "logs");
                try
                {
                    Directory.CreateDirectory(logDir);
                    File.AppendAllText(Path.Combine(logDir, "windows-launcher.log"),
                        DateTimeOffset.UtcNow.ToString("o") + " " + failure.Message + Environment.NewLine);
                }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
                MessageBox.Show("Não foi possível iniciar a PIA. " + failure.Message +
                    "\n\nConsulte os arquivos em " + logDir + ".", "PIA",
                    MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }
            finally
            {
                launch.ReleaseMutex();
            }
        }
    }

    private static void Start(string home)
    {
        var tools = Path.Combine(home, "tools");
        var uv = Path.Combine(tools, "uv.exe");
        var pythonHome = Path.Combine(home, "runtime", "python");
        var version = File.ReadAllText(Path.Combine(home, "seed.version")).Trim();
        if (!Regex.IsMatch(version, @"\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\z"))
            throw new InvalidOperationException("Versão da instalação inválida. Reinstale a PIA.");
        var seed = Path.Combine(home, "seed", version);
        var bootstrap = Path.Combine(home, "bootstrap.py");
        if (!File.Exists(bootstrap) || !File.Exists(Path.Combine(seed, "release.json")) || !File.Exists(uv))
            throw new InvalidOperationException("Arquivos da instalação ausentes. Reinstale a PIA.");

        Environment.SetEnvironmentVariable("PIA_INSTALL_HOME", home);
        Environment.SetEnvironmentVariable("PIA_INSTALLED_LAUNCHER", Path.Combine(home, "PIA.exe"));
        Environment.SetEnvironmentVariable("UV_PYTHON_INSTALL_DIR", pythonHome);
        Environment.SetEnvironmentVariable("UV_PYTHON_NO_REGISTRY", "1");
        Environment.SetEnvironmentVariable("UV_CACHE_DIR", Path.Combine(home, "cache", "uv"));
        foreach (var key in new[] { "VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH", "UV_PYTHON" })
            Environment.SetEnvironmentVariable(key, null);
        Environment.SetEnvironmentVariable("PATH", string.Join(Path.PathSeparator.ToString(), new[] {
            tools, Path.Combine(tools, "ffmpeg", "bin"), Path.Combine(tools, "sox"),
            Environment.GetEnvironmentVariable("PATH")
        }));

        const string find = "--no-config python find --managed-python --no-project 3.12";
        var result = Run(uv, find, home);
        if (result.Item1 != 0)
        {
            var install = Run(uv, "--no-config python install --no-bin 3.12", home);
            if (install.Item1 != 0)
                throw new InvalidOperationException("Falha ao preparar o Python 3.12 (código " + install.Item1 + ").");
            result = Run(uv, find, home);
        }
        var python = result.Item2.Trim();
        if (result.Item1 != 0 || !Path.IsPathRooted(python) ||
            !Path.GetFullPath(python).StartsWith(pythonHome + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase) ||
            !File.Exists(python))
            throw new InvalidOperationException("Python 3.12 gerenciado não encontrado.");

        var launch = Run(python, Quote(bootstrap) + " --home " + Quote(home) + " --seed " + Quote(seed), home);
        if (launch.Item1 != 0)
            throw new InvalidOperationException("Falha na inicialização da PIA (código " + launch.Item1 + ").");
    }

    private static string Quote(string path)
    {
        var trimmed = path.TrimEnd('\\');
        return "\"" + path + new string('\\', path.Length - trimmed.Length) + "\"";
    }

    private static Tuple<int, string> Run(string executable, string arguments, string directory)
    {
        var start = new ProcessStartInfo(executable, arguments)
        {
            WorkingDirectory = directory,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
        };
        using (var process = Process.Start(start))
        {
            var stdout = process.StandardOutput.ReadToEndAsync();
            var stderr = process.StandardError.ReadToEndAsync();
            process.WaitForExit();
            stderr.GetAwaiter().GetResult();
            return Tuple.Create(process.ExitCode, stdout.GetAwaiter().GetResult());
        }
    }
}
