'use strict';

const Homey = require('homey');
const { HomeyAPI } = require('homey-api');
const { EventDrivenObserver } = require('./observer');

class HomeautomatObserverApp extends Homey.App {
  async onInit() {
    this.observer = new EventDrivenObserver({
      settings: this.homey.settings,
      log: (message) => this.log(message),
      createApi: () => HomeyAPI.createAppAPI({ homey: this.homey }),
    });
    await this.observer.start();
  }

  async onUninit() {
    if (this.observer) await this.observer.stop();
  }
}

module.exports = HomeautomatObserverApp;
