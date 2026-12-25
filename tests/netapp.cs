// A WinForms app for tests, right of every monitor and never activated. UI Automation runs the code of a WinForms
// control inside its call, so the call comes back only when that code is done.
//     "Waits", "Tool waits" (in a tool bar), "Item waits..." (in "Menu") and "Check waits" run a message loop of
//     their own until "Done" is pressed, as a dialog does until it is answered; "Fails" does its work, then
//     raises an error; "Delete everything" is the second item of "Menu"
//     a radio button "Choice", and a text field "Name" that opens a dialog with "Fine" as it loses the focus while
//     its text is "odd", and doesn't let the focus go before that is pressed
// It prints its window handles as one JSON line, then "pressed ..." for each press, until stdin closes. Arguments:
//     painted    a window with nothing but the painted buttons "Save", "Open" and "Delete"
//     asks       an empty window and a dialog of it with the label "Details:", the question in a read-only field, a
//                password field that is read-only too, "OK" and "Cancel"
//     plain      without the visual styles that nearly every app switches on: its buttons are of another class then
using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

// A menu that opens below its menu bar, where WinForms would put it on the nearest screen for the person to see. It
// lies a little over the bar, as usual: UI Automation lists only items that touch the bar.
class Popup : ToolStripDropDownMenu {
    protected override void WndProc(ref Message m) {
        if (m.Msg == 0x46 && OwnerItem != null && OwnerItem.Owner != null) {  // WM_WINDOWPOSCHANGING
            Point at = OwnerItem.Owner.PointToScreen(new Point(OwnerItem.Bounds.Left, OwnerItem.Bounds.Bottom - 2));
            int x = 2 * IntPtr.Size, flags = x + 16;  // in a WINDOWPOS
            Marshal.WriteInt32(m.LParam, x, at.X);
            Marshal.WriteInt32(m.LParam, x + 4, at.Y);
            Marshal.WriteInt32(m.LParam, flags, Marshal.ReadInt32(m.LParam, flags) & ~2);  // SWP_NOMOVE
        }
        base.WndProc(ref m);
    }
}

class Quiet : Form {
    protected Quiet() {
        Rectangle all = SystemInformation.VirtualScreen;
        Text = "Overshoulder test app (.NET)";
        FormBorderStyle = FormBorderStyle.FixedToolWindow;
        ShowInTaskbar = false;
        StartPosition = FormStartPosition.Manual;
        Bounds = new Rectangle(all.Right + 60, all.Top + 60, 420, 160);
    }

    protected override bool ShowWithoutActivation { get { return true; } }

    protected override CreateParams CreateParams {
        get { CreateParams p = base.CreateParams; p.ExStyle |= 0x08000000; return p; }  // WS_EX_NOACTIVATE
    }

    protected static void Say(string line) { Console.WriteLine(line); Console.Out.Flush(); }
}

class Painted : Quiet {
    readonly Font font = new Font("Segoe UI", 12);

    public Painted() {
        BackColor = Color.White;
        Shown += delegate { Say("{\"main\": " + Handle.ToInt64() + "}"); };
    }

    protected override void OnPaint(PaintEventArgs e) {
        base.OnPaint(e);
        int left = 10;
        foreach (string name in new string[] { "Save", "Open", "Delete" }) {
            Rectangle box = new Rectangle(left, 30, 110, 40);
            e.Graphics.FillRectangle(Brushes.LightGray, box);
            e.Graphics.DrawRectangle(Pens.Black, box);
            TextRenderer.DrawText(e.Graphics, name, font, box, Color.Black,
                                  TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter);
            left += 130;
        }
    }
}

class Asks : Quiet {
    class Question : Quiet {
        public Question() {
            Text = "Confirm";
            Top += 200;
            Controls.Add(new Label { Text = "Details:", Bounds = new Rectangle(10, 10, 60, 20) });
            Controls.Add(new TextBox { Text = "All 3 files will be permanently deleted.", ReadOnly = true,
                                       Bounds = new Rectangle(80, 10, 300, 20) });
            Controls.Add(new TextBox { Text = "hunter2", ReadOnly = true, PasswordChar = '*',
                                       Bounds = new Rectangle(80, 40, 300, 20) });
            int left = 80;
            foreach (string name in new string[] { "OK", "Cancel" }) {
                string says = "pressed " + name;
                Button b = new Button { Text = name, Bounds = new Rectangle(left, 70, 80, 30) };
                b.Click += delegate { Say(says); };
                Controls.Add(b);
                left += 90;
            }
        }
    }

    public Asks() {
        Form question = new Question();
        Shown += delegate {
            question.Show(this);
            Say("{\"main\": " + Handle.ToInt64() + ", \"question\": " + question.Handle.ToInt64() + "}");
        };
    }
}

class NetApp : Quiet {
    bool done;

    class Check : Quiet {
        public bool Answered;

        public Check() {
            Top += 300;
            Button fine = new Button { Text = "Fine", Bounds = new Rectangle(10, 10, 80, 30) };
            fine.Click += delegate { Say("pressed Fine"); Answered = true; };
            Controls.Add(fine);
        }
    }

    NetApp() {
        Height = 220;
        Place(new Button(), "Waits", 10, Wait);
        Control answer = Place(new Button(), "Done", 100, delegate { done = true; });
        Place(new Button(), "Fails", 190, delegate { throw new InvalidOperationException("after its work"); });
        Place(new CheckBox(), "Check waits", 280, Wait);
        Place(new RadioButton(), "Choice", 10, delegate { }).Top = 110;
        TextBox name = new TextBox { AccessibleName = "Name", Bounds = new Rectangle(100, 115, 170, 20) };
        name.Validating += delegate {
            if (name.Text != "odd") return;
            using (Check check = new Check()) {
                check.Show(this);
                while (!check.Answered) { WaitMessage(); Application.DoEvents(); }
            }
        };
        Controls.Add(name);
        ToolStrip bar = new ToolStrip();
        bar.Items.Add(new ToolStripButton("Tool waits", null, delegate { Say("pressed Tool waits"); Wait(); }));
        bar.Items.Add(new ToolStripButton("Under the menu", null, delegate { Say("pressed Under the menu"); }));
        Controls.Add(bar);
        MenuStrip menus = new MenuStrip();
        ToolStripMenuItem menu = new ToolStripMenuItem("Menu");
        menu.DropDown = new Popup();
        menu.DropDownItems.Add("&Item waits, with a name long enough to lie over the tool bar", null,
                               delegate { Say("pressed Item waits"); Wait(); });
        menu.DropDownItems.Add("&Delete everything", null, delegate { Say("pressed Delete everything"); });
        menus.Items.Add(menu);
        Controls.Add(menus);
        Shown += delegate { Say("{\"main\": " + Handle.ToInt64() + ", \"done\": " + answer.Handle.ToInt64() + "}"); };
    }

    Control Place(Control c, string name, int left, Action act) {
        c.Text = name;
        c.SetBounds(left, 60, 80, 40);
        c.Click += delegate { Say("pressed " + name); act(); };
        Controls.Add(c);
        return c;
    }

    void Wait() {
        done = false;
        while (!done) { WaitMessage(); Application.DoEvents(); }
    }

    [DllImport("user32.dll")]
    static extern bool WaitMessage();

    [STAThread]
    static void Main(string[] args) {
        Thread end = new Thread(delegate() { Console.In.ReadToEnd(); Environment.Exit(0); });
        end.IsBackground = true;
        end.Start();
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
        Application.ThreadException += delegate { };
        string kind = args.Length > 0 ? args[0] : "";
        if (kind != "plain") Application.EnableVisualStyles();
        Application.Run(kind == "painted" ? new Painted() : kind == "asks" ? new Asks() : (Form)new NetApp());
    }
}
