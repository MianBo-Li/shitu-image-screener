"""Rebuild the native vector logo and its raster exports. Requires Pillow.

All formats share the paths below; PNGs are supersampled from those same
quadratic/cubic curves. No tracing of presentation-board text or backgrounds.
"""
from pathlib import Path
import json
import zipfile
from xml.etree import ElementTree
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
GREEN = '#245846'
CREAM = '#F6F4EC'
SIZES = (16, 24, 32, 48, 64, 128, 256)
HAIR = [('M',72,230), ('L',148,142), ('Q',156,132,165,142),
        ('L',248,232), ('Q',256,242,265,232), ('L',347,142),
        ('Q',356,132,365,142), ('L',440,230)]
FRAME = [('M',72,280), ('Q',72,270,82,270), ('L',430,270),
         ('Q',440,270,440,280), ('C',440,352,404,392,354,392),
         ('C',310,392,278,370,256,326), ('C',234,370,202,392,158,392),
         ('C',108,392,72,352,72,280), ('Z',)]
LEFT = [('M',100,294), ('L',234,294), ('C',214,337,190,365,158,365),
        ('C',124,365,104,339,100,294), ('Z',)]
RIGHT = [('M',278,294), ('L',412,294), ('C',408,339,388,365,354,365),
         ('C',322,365,298,337,278,294), ('Z',)]


def d(path):
    return ' '.join(str(value) for command in path for value in command)


def svg(color=GREEN, tile=False):
    background = f'<rect width="512" height="512" rx="104" fill="{GREEN}"/>' if tile else ''
    transform = 'translate(25.6 25.6) scale(.9)' if tile else ''
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512" role="img" aria-labelledby="title desc">
  <title id="title">绵绵有方 · 李绵博个人标志</title>
  <desc id="desc">M 形发型与顺时针横放的 B 形眼镜组成的抽象人物标志。</desc>
  {background}
  <g transform="{transform}">
    <path d="{d(HAIR)}" fill="none" stroke="{color}" stroke-width="40" stroke-linecap="round" stroke-linejoin="round"/>
    <path d="{d(FRAME)} {d(LEFT)} {d(RIGHT)}" fill="{color}" fill-rule="evenodd"/>
  </g>
</svg>
'''


def points(commands):
    out = []
    for command in commands:
        op, *v = command
        if op in ('M', 'L'):
            current = tuple(v)
            out.append(current)
        elif op in ('Q', 'C'):
            start = current
            for step in range(1, 81):
                t = step / 80
                u = 1 - t
                if op == 'Q':
                    p = tuple(u*u*start[i] + 2*u*t*v[i] + t*t*v[i+2] for i in (0,1))
                else:
                    p = tuple(u**3*start[i] + 3*u*u*t*v[i] + 3*u*t*t*v[i+2] + t**3*v[i+4] for i in (0,1))
                out.append(p)
            current = out[-1]
        elif op == 'Z':
            out.append(out[0])
    return out


def raster(size, color=GREEN, tile=False):
    # At least 4x supersampling; small ICO frames use 16x for clean curves.
    scale = max(4, min(16, 512 // size))
    side = size * scale
    unit = side / 512
    image = Image.new('RGBA', (side, side))
    if tile:
        ImageDraw.Draw(image).rounded_rectangle((0,0,side-1,side-1), radius=104*unit, fill=GREEN)
    mask = Image.new('L', (side, side))
    draw = ImageDraw.Draw(mask)
    factor = .9 if tile else 1
    offset = 25.6 if tile else 0
    def coords(path):
        return [((x*factor+offset)*unit, (y*factor+offset)*unit) for x,y in points(path)]
    hair = coords(HAIR)
    width = round(40 * factor * unit)
    draw.line(hair, fill=255, width=width, joint='curve')
    radius = width/2
    # Union of disks avoids tiny cracks at densely sampled curved joins.
    for x,y in hair:
        draw.ellipse((x-radius,y-radius,x+radius,y+radius), fill=255)
    draw.polygon(coords(FRAME), fill=255)
    for lens in (LEFT,RIGHT):
        draw.polygon(coords(lens), fill=0)
    ink = Image.new('RGBA', (side,side), color)
    ink.putalpha(mask)
    image = Image.alpha_composite(image,ink)
    return image.resize((size,size), Image.Resampling.LANCZOS)


def main():
    for filename, color, tile in [('logo.svg', GREEN, False), ('logo-white.svg', CREAM, False), ('app-icon.svg', CREAM, True)]:
        value = svg(color,tile)
        ElementTree.fromstring(value)
        (ROOT / filename).write_text(value, encoding='utf-8')
    for size in (256,512,1024):
        raster(size).save(ROOT / f'logo-transparent-{size}.png')
    raster(1024, CREAM).save(ROOT / 'logo-white-transparent-1024.png')
    raster(1024, CREAM, True).save(ROOT / 'app-icon-1024.png')
    frames = [raster(size, CREAM, True) for size in SIZES]
    frames[-1].save(ROOT / 'app-icon.ico', format='ICO', sizes=[(s,s) for s in SIZES], append_images=frames[:-1])
    # A simple contact sheet for visual inspection on both light and dark surfaces.
    sheet = Image.new('RGB', (1400,900), CREAM)
    draw = ImageDraw.Draw(sheet)
    regular = 'C:/Windows/Fonts/msyh.ttc'
    bold = 'C:/Windows/Fonts/msyhbd.ttc'
    font = lambda n: ImageFont.truetype(regular,n)
    draw.text((60,40),'绵绵有方 · 独立标志资产', font=ImageFont.truetype(bold,32),fill=GREEN)
    draw.line((60,105,1340,105),fill=GREEN,width=2)
    sheet.paste(raster(480),(80,130),raster(480))
    draw.text((205,610),'透明主标志',font=font(24),fill=GREEN)
    icon = raster(360,CREAM,True)
    sheet.paste(icon,(780,175),icon)
    draw.text((830,560),'Windows 应用图标',font=font(24),fill=GREEN)
    draw.text((60,700),'ICO 实际尺寸：',font=font(22),fill=GREEN)
    x = 260
    for size,frame in zip(SIZES[:-1], frames[:-1]):
        sheet.paste(frame,(x,730),frame)
        draw.text((x,872),str(size),font=font(16),fill=GREEN)
        x += max(100,size+40)
    sheet.save(ROOT / 'preview.png')
    ico = Image.open(ROOT / 'app-icon.ico')
    assert ico.ico.sizes() == {(s,s) for s in SIZES}
    for size in SIZES:
        frame = ico.ico.getimage((size,size))
        assert frame.mode == 'RGBA' and frame.getchannel('A').getextrema() == (0,255)
    for name in ('logo-transparent-1024.png','logo-white-transparent-1024.png','app-icon-1024.png'):
        exported = Image.open(ROOT/name)
        assert exported.mode == 'RGBA' and exported.getchannel('A').getextrema() == (0,255)
    readme = '''绵绵有方 · 李绵博个人标志 / v1

设计：M 形发型 + 横放的 B 形眼镜。主色 #245846，反白色 #F6F4EC。
本目录是从确认的设计方向重新绘制的独立矢量资产，无背景截图或嵌入位图。

logo.svg：深绿主标志，透明背景，可无损缩放、编辑路径。
logo-white.svg：米白反白标志，透明背景，适合深色底。
app-icon.svg：深绿圆角底、米白标志，四角透明。
logo-transparent-256/512/1024.png：深绿标志，真正的 RGBA 透明背景。
logo-white-transparent-1024.png：米白标志，透明背景。
app-icon-1024.png：应用图标，1024×1024，四角透明。
app-icon.ico：含 16、24、32、48、64、128、256 像素的 Windows 图标。
preview.png：预览图，非透明资产。
build_assets.py：同一组曲线路径生成 SVG/PNG/ICO 的脚本，依赖 Pillow。

建议：主标志适用于网页署名，应用图标适用于桌面和浏览器标签。
保持宽高比，不拉伸；留白已包含在 512×512 画布内。
以上资产已导出，尚未修改拾图的软件界面或替换程序图标。
'''
    (ROOT/'使用说明.txt').write_text(readme,encoding='utf-8-sig')
    archive = ROOT.parent/'绵绵有方_Logo资产_v1.zip'
    with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED) as out:
        for path in sorted(ROOT.iterdir()):
            if path.is_file():
                out.write(path, f'绵绵有方_Logo资产_v1/{path.name}')
    print(json.dumps({'archive':str(archive),'ico_sizes':sorted(ico.ico.sizes()),'alpha':'verified','svg':'parsed'},ensure_ascii=False))


if __name__ == '__main__':
    main()
