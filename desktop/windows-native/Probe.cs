using System;
using System.Diagnostics;
using System.Collections.Generic;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net;
using System.Reflection;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

[assembly: AssemblyTitle("Hearwire Tray Benchmark")]
[assembly: AssemblyVersion("0.1.0.0")]

internal sealed class Probe : Form
{
    private readonly NotifyIcon icon;
    private readonly MenuItem state;
    private readonly System.Windows.Forms.Timer stop;
    private HttpWebRequest request;

    private Probe(Uri hub, string token, string folder, int duration)
    {
        state = new MenuItem("Waiting for hub") { Enabled = false };
        icon = new NotifyIcon
        {
            Icon = SystemIcons.Information, Text = "Hearwire benchmark",
            ContextMenu = new ContextMenu(new[] { state, new MenuItem("Quit", (s, e) => Close()) }),
            Visible = true,
        };
        File.WriteAllText(Path.Combine(folder, "icon"),
            ((double)Stopwatch.GetTimestamp() / Stopwatch.Frequency).ToString("R", CultureInfo.InvariantCulture)
            + " " + Process.GetCurrentProcess().Id);
        stop = new System.Windows.Forms.Timer { Interval = duration + 3000 };
        stop.Tick += (s, e) => Close();
        stop.Start();
        IntPtr windowHandle = Handle;
        request = (HttpWebRequest)WebRequest.Create(new Uri(hub, "/v1/events"));
        request.AllowAutoRedirect = false;
        request.Proxy = null;
        request.ReadWriteTimeout = 25000;
        request.Headers[HttpRequestHeader.Authorization] = "Bearer " + token;
        new Thread(() => Follow(request, folder)) { IsBackground = true }.Start();
    }

    private void Follow(HttpWebRequest stream, string folder)
    {
        try
        {
            using (var response = stream.GetResponse())
            using (var reader = new StreamReader(response.GetResponseStream()))
            {
                string line;
                string kind = "";
                while ((line = reader.ReadLine()) != null)
                {
                    if (line.StartsWith("event: ")) kind = line.Substring(7);
                    if (line == "") kind = "";
                    if (kind != "state" || !line.StartsWith("data: ")) continue;
                    var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(line.Substring(6));
                    bool muted = data.ContainsKey("muted") && object.Equals(data["muted"], true);
                    string speaker = data.ContainsKey("speaker") ? Convert.ToString(data["speaker"]) : "";
                    var clean = speaker.ToCharArray();
                    for (int i = 0; i < clean.Length; i++)
                        if (char.IsControl(clean[i]) || char.GetUnicodeCategory(clean[i]) == UnicodeCategory.Format)
                            clean[i] = ' ';
                    speaker = new string(clean);
                    string label = muted ? "Muted" : "Speaker: " + speaker;
                    BeginInvoke(new Action(() =>
                    {
                        state.Text = label;
                        icon.Text = ("Hearwire - " + label).Substring(0, Math.Min(63, 11 + label.Length));
                        File.WriteAllText(Path.Combine(folder, "ready"), "");
                    }));
                }
            }
        }
        catch (IOException) { }
        catch (WebException) { }
        catch (InvalidOperationException) { }
    }

    protected override void SetVisibleCore(bool value)
    {
        base.SetVisibleCore(false);
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            stop.Dispose();
            request.Abort();
            icon.Dispose();
        }
        base.Dispose(disposing);
    }

    [STAThread]
    private static int Main(string[] args)
    {
        Uri hub;
        double seconds;
        if (args.Length != 4 || !Uri.TryCreate(args[0], UriKind.Absolute, out hub)
            || !hub.IsLoopback || hub.Scheme != "http" || hub.UserInfo != ""
            || !double.TryParse(args[3], NumberStyles.Float, CultureInfo.InvariantCulture, out seconds)
            || seconds <= 0 || seconds > 3600) return 2;

        Application.EnableVisualStyles();
        Application.Run(new Probe(hub, args[1], args[2], (int)(seconds * 1000)));
        return 0;
    }
}
