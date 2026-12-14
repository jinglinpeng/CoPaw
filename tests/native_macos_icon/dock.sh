set -eu
tile() {
  printf '<dict><key>tile-data</key><dict><key>file-data</key><dict><key>_CFURLString</key><string>%s/</string><key>_CFURLStringType</key><integer>0</integer></dict></dict><key>tile-type</key><string>file-tile</string></dict>' "$1"
}
# A consistent Dock row, scoped to the CI runner's disposable user.
defaults write com.apple.dock persistent-apps -array "$(tile "$BASE_APP")" "$(tile "$HEAD_APP")" "$(tile '/System/Applications/Calculator.app')" "$(tile '/System/Applications/System Settings.app')"
defaults write com.apple.dock autohide -bool false
defaults write com.apple.dock magnification -bool false
defaults write com.apple.dock show-recents -bool false
defaults write com.apple.dock tilesize -int 108
killall Dock || true
sleep 7
screencapture -x -m evidence/dock.png || echo "Dock screenshot unavailable"
if [[ "$(sw_vers -productVersion | cut -d. -f1)" == "15" ]]; then
    if open -a Launchpad; then
        sleep 3
        screencapture -x -m evidence/launchpad.png || true
        swift - <<'SWIFT'
import CoreGraphics
import Foundation
guard CGPreflightPostEventAccess() else {
    print("Launchpad search is unavailable on this runner")
    exit(0)
}
for key:CGKeyCode in [12,13,14,45,35,0,13] {
    for down in [true,false] {
        CGEvent(keyboardEventSource:nil,virtualKey:key,keyDown:down)?.post(tap:.cghidEventTap)
    }
    usleep(120000)
}
SWIFT
        sleep 2
        screencapture -x -m evidence/launchpad-search.png || true
    fi
fi
