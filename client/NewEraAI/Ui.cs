using System.Drawing;
using System.Drawing.Drawing2D;

namespace NewEraAI
{
    public static class Theme
    {
        public static readonly Color Blue = Color.FromArgb(0x25, 0x63, 0xEB);
        public static readonly Color BlueDark = Color.FromArgb(0x1D, 0x4E, 0xD8);
        public static readonly Color BlueLight = Color.FromArgb(0xEF, 0xF6, 0xFF);
        public static readonly Color Text = Color.FromArgb(0x0F, 0x17, 0x2A);
        public static readonly Color Muted = Color.FromArgb(0x64, 0x74, 0x8B);
        public static readonly Color Line = Color.FromArgb(0xE2, 0xE8, 0xF0);
        public static readonly Color Bg = Color.FromArgb(0xF5, 0xF7, 0xFB);
        public static readonly Color Ok = Color.FromArgb(0x16, 0xA3, 0x4A);
        public static readonly Color Err = Color.FromArgb(0xDC, 0x26, 0x26);
        public static readonly Color Warn = Color.FromArgb(0xD9, 0x77, 0x06);

        public static Font Font(float size, bool bold = false)
        {
            return new Font("Microsoft YaHei UI", size, bold ? FontStyle.Bold : FontStyle.Regular, GraphicsUnit.Point);
        }

        public static GraphicsPath RoundRect(RectangleF r, float radius)
        {
            var path = new GraphicsPath();
            float d = radius * 2;
            path.AddArc(r.X, r.Y, d, d, 180, 90);
            path.AddArc(r.Right - d, r.Y, d, d, 270, 90);
            path.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
            path.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }
    }

    public class RoundedButton : Control
    {
        public bool Primary { get; set; } = true;
        public bool Busy { get; set; }
        public string BusyText { get; set; } = "请稍候…";
        private bool _hover, _down;

        public RoundedButton()
        {
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer |
                     ControlStyles.UserPaint | ControlStyles.ResizeRedraw | ControlStyles.SupportsTransparentBackColor, true);
            BackColor = Color.Transparent;
            Cursor = Cursors.Hand;
            Font = Theme.Font(10.5f, true);
            TabStop = true;
        }

        protected override void OnMouseEnter(EventArgs e) { _hover = true; Invalidate(); base.OnMouseEnter(e); }
        protected override void OnMouseLeave(EventArgs e) { _hover = false; _down = false; Invalidate(); base.OnMouseLeave(e); }
        protected override void OnMouseDown(MouseEventArgs e) { _down = true; Invalidate(); base.OnMouseDown(e); }
        protected override void OnMouseUp(MouseEventArgs e) { _down = false; Invalidate(); base.OnMouseUp(e); }
        protected override void OnEnabledChanged(EventArgs e) { Invalidate(); base.OnEnabledChanged(e); }
        protected override void OnGotFocus(EventArgs e) { Invalidate(); base.OnGotFocus(e); }
        protected override void OnLostFocus(EventArgs e) { Invalidate(); base.OnLostFocus(e); }

        protected override void OnKeyDown(KeyEventArgs e)
        {
            if (e.KeyCode == Keys.Enter || e.KeyCode == Keys.Space)
            {
                OnClick(EventArgs.Empty);
                e.Handled = true;
            }
            base.OnKeyDown(e);
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            var g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            var r = new RectangleF(0.5f, 0.5f, Width - 1f, Height - 1f);
            using (var path = Theme.RoundRect(r, 8f))
            {
                Color fill, border, fore;
                if (!Enabled || Busy)
                {
                    fill = Primary ? Color.FromArgb(0x93, 0xB4, 0xF5) : Color.White;
                    border = Primary ? fill : Theme.Line;
                    fore = Primary ? Color.White : Color.FromArgb(0x94, 0xA3, 0xB8);
                }
                else if (Primary)
                {
                    fill = _down ? Color.FromArgb(0x1E, 0x40, 0xAF) : (_hover ? Theme.BlueDark : Theme.Blue);
                    border = fill;
                    fore = Color.White;
                }
                else
                {
                    fill = _down ? Color.FromArgb(0xDB, 0xE8, 0xFE) : (_hover ? Theme.BlueLight : Color.White);
                    border = Theme.Blue;
                    fore = Theme.Blue;
                }
                using (var b = new SolidBrush(fill)) g.FillPath(b, path);
                using (var p = new Pen(border, 1f)) g.DrawPath(p, path);
                string text = Busy ? BusyText : Text;
                TextRenderer.DrawText(g, text ?? "", Font, new Rectangle(0, 0, Width, Height), fore,
                    TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.EndEllipsis | TextFormatFlags.NoPrefix);
                if (Focused && Enabled && !Busy)
                {
                    using (var p2 = new Pen(Color.FromArgb(0x93, 0xC5, 0xFD), 2f)) g.DrawPath(p2, path);
                }
            }
        }
    }

    public class FlatLink : Label
    {
        public FlatLink()
        {
            AutoSize = true;
            Font = Theme.Font(9f);
            ForeColor = Theme.Blue;
            BackColor = Color.Transparent;
            Cursor = Cursors.Hand;
        }
        protected override void OnMouseEnter(EventArgs e) { Font = new Font(Font, FontStyle.Underline); base.OnMouseEnter(e); }
        protected override void OnMouseLeave(EventArgs e) { Font = new Font(Font, FontStyle.Regular); base.OnMouseLeave(e); }
    }

    /// <summary>1px 描边卡片容器（扁平风格，无阴影无圆角渐变）。</summary>
    public class BorderPanel : Panel
    {
        public Color BorderColor { get; set; } = Theme.Line;
        public BorderPanel()
        {
            SetStyle(ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer |
                     ControlStyles.UserPaint | ControlStyles.ResizeRedraw, true);
            BackColor = Color.White;
        }
        protected override void OnPaint(PaintEventArgs e)
        {
            base.OnPaint(e);
            using (var pen = new Pen(BorderColor))
                e.Graphics.DrawRectangle(pen, 0, 0, Width - 1, Height - 1);
        }
    }
}
