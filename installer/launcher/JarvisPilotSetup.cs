using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;

[assembly: AssemblyTitle("Jarvis Pilot Setup")]
[assembly: AssemblyDescription("Jarvis Pilot one-click installer launcher")]
[assembly: AssemblyCompany("Jarvis Pilot contributors")]
[assembly: AssemblyProduct("Jarvis Pilot")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

namespace JarvisPilot.SetupLauncher
{
    internal static class Program
    {
        private static string QuoteArgument(string value)
        {
            if (value == null)
            {
                value = string.Empty;
            }
            if (value.Length > 0 && value.IndexOfAny(new[] { ' ', '\t', '\n', '\v', '"' }) < 0)
            {
                return value;
            }

            StringBuilder quoted = new StringBuilder();
            quoted.Append('"');
            int backslashes = 0;
            foreach (char ch in value)
            {
                if (ch == '\\')
                {
                    backslashes++;
                }
                else if (ch == '"')
                {
                    quoted.Append('\\', backslashes * 2 + 1);
                    quoted.Append('"');
                    backslashes = 0;
                }
                else
                {
                    if (backslashes > 0)
                    {
                        quoted.Append('\\', backslashes);
                        backslashes = 0;
                    }
                    quoted.Append(ch);
                }
            }
            if (backslashes > 0)
            {
                quoted.Append('\\', backslashes * 2);
            }
            quoted.Append('"');
            return quoted.ToString();
        }

        private static int Fail(string message)
        {
            Console.Error.WriteLine(message);
            try
            {
                if (!Console.IsInputRedirected)
                {
                    Console.Error.WriteLine();
                    Console.Error.WriteLine("Press Enter to close.");
                    Console.ReadLine();
                }
            }
            catch (Exception)
            {
                // Best-effort pause only; the exit code is what matters.
            }
            return 1;
        }

        private static int Main(string[] args)
        {
            string exePath = Assembly.GetExecutingAssembly().Location;
            string baseDir = Path.GetDirectoryName(exePath);
            if (string.IsNullOrEmpty(baseDir))
            {
                return Fail("Could not locate the Jarvis Pilot installer folder.");
            }

            string setupPath = Path.Combine(baseDir, "setup.ps1");
            if (!File.Exists(setupPath))
            {
                return Fail("Jarvis Pilot setup.ps1 was not found next to this launcher: " + setupPath);
            }

            StringBuilder arguments = new StringBuilder();
            arguments.Append("-NoProfile -ExecutionPolicy Bypass -File ");
            arguments.Append(QuoteArgument(setupPath));
            foreach (string arg in args)
            {
                arguments.Append(' ');
                arguments.Append(QuoteArgument(arg));
            }

            try
            {
                ProcessStartInfo startInfo = new ProcessStartInfo();
                startInfo.FileName = "powershell.exe";
                startInfo.Arguments = arguments.ToString();
                startInfo.WorkingDirectory = baseDir;
                startInfo.UseShellExecute = false;
                using (Process process = Process.Start(startInfo))
                {
                    if (process == null)
                    {
                        return Fail("Could not start Windows PowerShell.");
                    }
                    process.WaitForExit();
                    if (process.ExitCode != 0)
                    {
                        return Fail("Jarvis Pilot setup exited with code " + process.ExitCode + ".");
                    }
                    return 0;
                }
            }
            catch (Exception exc)
            {
                return Fail("Could not start Windows PowerShell: " + exc.Message);
            }
        }
    }
}
