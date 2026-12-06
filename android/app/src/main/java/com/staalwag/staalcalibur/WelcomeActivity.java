package com.staalwag.staalcalibur;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;

import com.google.androidbrowserhelper.trusted.LauncherActivity;

/** Native start screen. "Get Started" opens the live app (the website, full screen). */
public class WelcomeActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_welcome);
        findViewById(R.id.get_started).setOnClickListener(v -> {
            // NEW_TASK is required. Without it LauncherActivity relaunches itself in a
            // new task, sees two copies of itself alive, assumes the app is already
            // open and quits without opening the site. That made Get Started do nothing.
            Intent open = new Intent(this, LauncherActivity.class);
            open.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(open);
            finish();
        });
    }
}
