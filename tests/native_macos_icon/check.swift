import AppKit
import Foundation

func bitmap(_ n: Int, _ h: Int? = nil) -> NSBitmapImageRep {
    let height = h ?? n
    return NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: n, pixelsHigh: height,
                           bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true,
                           isPlanar: false, colorSpaceName: .deviceRGB,
                           bytesPerRow: n*4, bitsPerPixel: 32)!
}
func draw(_ image: NSImage, _ n: Int) -> NSBitmapImageRep {
    let rep = bitmap(n)
    NSGraphicsContext.saveGraphicsState()
    let context = NSGraphicsContext(bitmapImageRep: rep)!
    NSGraphicsContext.current = context
    context.imageInterpolation = .high
    image.draw(in: NSRect(x:0, y:0, width:n, height:n),
               from: .zero, operation: .copy, fraction: 1)
    NSGraphicsContext.restoreGraphicsState()
    return rep
}
func bounds(_ rep: NSBitmapImageRep) -> [Int] {
    let n = rep.pixelsWide
    var left=n, top=n, right=0, bottom=0
    let pixels=rep.bitmapData!
    for y in 0..<n {
        for x in 0..<n where pixels[y*rep.bytesPerRow+x*4+3] >= 128 {
            left=min(left,x); top=min(top,y); right=max(right,x+1); bottom=max(bottom,y+1)
        }
    }
    return [left,top,right,bottom]
}
func write(_ rep: NSBitmapImageRep,_ name: String) throws {
    try rep.representation(using:.png,properties:[:])!.write(to:URL(fileURLWithPath:"evidence/"+name+".png"))
}
let args=CommandLine.arguments
if args[1]=="--sizes" {
    let folder=URL(fileURLWithPath:args[2])
    for points in [16,32,128,256,512] {
        for scale in [1,2] {
            let n=points*scale
            let name="icon_\(points)x\(points)"+(scale==2 ? "@2x" : "")+".png"
            let img=NSImage(contentsOf:folder.appendingPathComponent(name))!
            let size=img.representations[0]
            precondition(size.pixelsWide==n && size.pixelsHigh==n)
            let measured=bounds(draw(img,n))
            let ideal=Double(n)*96.0/1024.0
            let margins=[measured[0],measured[1],n-measured[2],n-measured[3]]
            print(name,"opaque bounds",measured)
            precondition(margins.allSatisfy{ abs(Double($0)-ideal)<=1.0 })
        }
    }
    exit(0)
}
let app=NSApplication.shared
let workspace=NSWorkspace.shared
let files=[args[1], args[2], "/System/Applications/Calculator.app", "/System/Applications/System Settings.app"]
let images=files.map{ workspace.icon(forFile:$0) }
let names=["Before","PR 9264","Calculator","System Settings"]
var good = true
for n in [32,64,128,256,512] {
    var widths=[Int]()
    for i in images.indices {
        let rep=draw(images[i],n)
        let b=bounds(rep)
        widths.append(b[2]-b[0])
        if n==512 { try write(rep, "workspace-\(i)") }
    }
    print("AppKit",n,"px  width at 50% alpha (before, PR, Calculator, Settings):",widths)
    if n >= 128 && abs(Double(widths[1])/Double(n)-0.8125)>0.035 {good=false}
}
let mac=ProcessInfo.processInfo.operatingSystemVersion
let sheet=bitmap(1088,504)
NSGraphicsContext.saveGraphicsState()
let context=NSGraphicsContext(bitmapImageRep:sheet)!
NSGraphicsContext.current=context
NSColor(calibratedRed:0.90,green:0.92,blue:0.95,alpha:1).setFill()
NSBezierPath(rect:NSRect(x:0,y:0,width:1088,height:504)).fill()
func text(_ value: String,_ x: CGFloat,_ y: CGFloat,_ size: CGFloat,_ weight: NSFont.Weight,center: Bool=false) {
    let attrs:[NSAttributedString.Key:Any]=[.font:NSFont.systemFont(ofSize:size,weight:weight),
        .foregroundColor:NSColor(calibratedWhite:0.16,alpha:1)]
    let s=value as NSString
    s.draw(at:NSPoint(x:center ? x-s.size(withAttributes:attrs).width/2 : x,y:y),withAttributes:attrs)
}
text("macOS \(mac.majorVersion).\(mac.minorVersion)  ·  QwenPaw Desktop",32,451,26,.semibold)
text("System app icons from NSWorkspace  /  192 px and 64 px",32,417,18,.regular)
for i in images.indices {
    let x=CGFloat(154+260*i)
    for (pixels,y) in [(192,186),(64,76)] {
        let n=CGFloat(pixels)
        images[i].draw(in:NSRect(x:x-n/2,y:CGFloat(y),width:n,height:n),from:.zero,operation:.sourceOver,fraction:1)
    }
    text(names[i],x,24,21,.medium,center:true)
}
NSGraphicsContext.restoreGraphicsState()
try write(sheet,"appkit")
if !good {
    print("Unexpected icon bounds in NSWorkspace. Inspect appkit.png.")
    exit(1)
}
