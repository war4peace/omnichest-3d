//go:build darwin

package macdesk

/*
#cgo CFLAGS: -x objective-c -fobjc-arc
#cgo LDFLAGS: -framework Foundation -framework UserNotifications
#import <Foundation/Foundation.h>
#import <UserNotifications/UserNotifications.h>
#include <stdlib.h>

// What macOS answered, to Go (notify_export_darwin.go).
extern void omnichestNoticeEvent(int kind, char *identifier, char *detail);

enum {
	omnichestNoticeClicked = 1,
	omnichestNoticeAllowed = 2,
	omnichestNoticeNotAllowed = 3,
	omnichestNoticeNotShown = 4,
	omnichestNoticeFailed = 5,
};

@interface OmniChestNoticeDelegate : NSObject <UNUserNotificationCenterDelegate>
@end

@implementation OmniChestNoticeDelegate
// A banner even while the helper is the app in front, which a menu-bar
// app is only while a window of its own is open.
- (void)userNotificationCenter:(UNUserNotificationCenter *)center
       willPresentNotification:(UNNotification *)notification
         withCompletionHandler:(void (^)(UNNotificationPresentationOptions))handler {
	handler(UNNotificationPresentationOptionBanner | UNNotificationPresentationOptionList);
}

// A click on the notification itself, in its banner or in Notification
// Center; closing it is no click.
- (void)userNotificationCenter:(UNUserNotificationCenter *)center
didReceiveNotificationResponse:(UNNotificationResponse *)response
         withCompletionHandler:(void (^)(void))handler {
	if ([response.actionIdentifier isEqualToString:UNNotificationDefaultActionIdentifier]) {
		omnichestNoticeEvent(omnichestNoticeClicked, (char *)response.notification.request.identifier.UTF8String, (char *)"");
	}
	handler();
}
@end

// Kept here: the center holds its delegate weakly.
static OmniChestNoticeDelegate *omnichestNoticeDelegate;

static char *omnichestWhy(NSError *error) {
	const char *why = error != nil ? error.localizedDescription.UTF8String : NULL;
	return (char *)(why != NULL ? why : "");
}

// Asks macOS whether the helper may show notifications: the first time,
// macOS asks the person (Options, Allow), and after that answers by
// itself. 0 when this is no app macOS knows, a program run outside its
// bundle, which the notification center would stop.
static int omnichestNoticesStart(void) {
	@autoreleasepool {
		if ([NSBundle mainBundle].bundleIdentifier == nil) {
			return 0;
		}
		UNUserNotificationCenter *center = [UNUserNotificationCenter currentNotificationCenter];
		omnichestNoticeDelegate = [OmniChestNoticeDelegate new];
		center.delegate = omnichestNoticeDelegate;
		[center requestAuthorizationWithOptions:UNAuthorizationOptionAlert
		                      completionHandler:^(BOOL granted, NSError *error) {
			omnichestNoticeEvent(granted ? omnichestNoticeAllowed : omnichestNoticeNotAllowed, (char *)"", omnichestWhy(error));
		}];
		return 1;
	}
}

// Shows a notification, if the person allows the helper's: what System
// Settings says now, so one turned on there since counts at once.
static void omnichestNoticeShow(const char *identifier, const char *title, const char *text) {
	@autoreleasepool {
		NSString *ident = [NSString stringWithUTF8String:identifier];
		NSString *heading = [NSString stringWithUTF8String:title];
		NSString *body = [NSString stringWithUTF8String:text];
		if (ident == nil || heading == nil || body == nil) {
			omnichestNoticeEvent(omnichestNoticeFailed, (char *)identifier, (char *)"its text is not UTF-8");
			return;
		}
		UNUserNotificationCenter *center = [UNUserNotificationCenter currentNotificationCenter];
		[center getNotificationSettingsWithCompletionHandler:^(UNNotificationSettings *settings) {
			if (settings.authorizationStatus != UNAuthorizationStatusAuthorized &&
			    settings.authorizationStatus != UNAuthorizationStatusProvisional) {
				omnichestNoticeEvent(omnichestNoticeNotShown, (char *)ident.UTF8String, (char *)"");
				return;
			}
			UNMutableNotificationContent *content = [UNMutableNotificationContent new];
			content.title = heading;
			content.body = body;
			UNNotificationRequest *request =
				[UNNotificationRequest requestWithIdentifier:ident content:content trigger:nil];
			[center addNotificationRequest:request withCompletionHandler:^(NSError *error) {
				if (error != nil) {
					omnichestNoticeEvent(omnichestNoticeFailed, (char *)ident.UTF8String, omnichestWhy(error));
				}
			}];
		}];
	}
}
*/
import "C"

import (
	"log/slog"
	"strings"
	"unsafe"
)

// What macOS answers, as omnichestNoticeEvent passes it on.
const (
	noticeClicked    = 1
	noticeAllowed    = 2
	noticeNotAllowed = 3
	noticeNotShown   = 4
	noticeFailed     = 5
)

// notices is the book of the notifications this run showed (notices.go);
// macOS's clicks reach it through omnichestNoticeEvent, which knows no tray.
var notices = &noticeBook{}

// startNotices asks macOS for the helper's notifications, and is false
// when this program is no app macOS knows.
func startNotices() bool { return C.omnichestNoticesStart() == 1 }

// showNotice shows a notification as `id`. Text that is not UTF-8, a
// file's name perhaps, is made so first, or macOS would take none of it.
func showNotice(id, title, text string) {
	cid := C.CString(id)
	ctitle := C.CString(strings.ToValidUTF8(title, "?"))
	ctext := C.CString(strings.ToValidUTF8(text, "?"))
	defer C.free(unsafe.Pointer(cid))
	defer C.free(unsafe.Pointer(ctitle))
	defer C.free(unsafe.Pointer(ctext))
	C.omnichestNoticeShow(cid, ctitle, ctext)
}

// noticeEvent is what macOS answered: a click, which runs what the
// notification was shown for, or how its question and a notification
// went, which is logged.
func noticeEvent(kind int, id, detail string) {
	switch kind {
	case noticeClicked:
		click := notices.clicked(id)
		if click == nil {
			slog.Info("a notification this run did not show was clicked; nothing to do", "id", id)
			return
		}
		slog.Info("a notification was clicked", "id", id)
		go click()
	case noticeAllowed:
		slog.Info("macOS shows the helper's notifications")
	case noticeNotAllowed:
		slog.Info("macOS does not show the helper's notifications: System Settings, Notifications, "+
			AppName+" turns them on", "why", detail)
	case noticeNotShown:
		slog.Info("a notification was not shown: the helper's are off in System Settings, "+
			"or macOS's question about them is not answered yet", "id", id)
	case noticeFailed:
		slog.Warn("macOS did not show a notification", "id", id, "error", detail)
	}
}
