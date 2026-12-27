<div align="center">

# Account Service

**One account for Stock Manager and Pet Manager, tied to neither.**

English · [简体中文](README.zh-CN.md)

</div>

The sign-in service shared by [Stock Manager](https://github.com/AnthonySUx/stock_manager) and [Pet Manager](https://github.com/AnthonySUx/pet_manager). It is still being designed, so there is nothing to install yet.

## Goals

- **Apps run on their own**: if one app stops, the other still works and people can still sign in.
- **People stay signed in**: if this service goes down, anyone already signed in keeps using both apps.
- **Passwords stay on the phone**: neither the password nor the key derived from it reaches an app's backend.
- **Anyone can host it**: you can run the whole set on your own server, with your own accounts and data.

## Features

- **Accounts**: Sign up, sign in, and verify an email address.
- **Password and email**: Change or reset the password, and change the email address.
- **Sign out everywhere**: End every session in both apps at once.
- **Password checks**: Confirm sensitive actions in an app, such as removing a member.
- **Account deletion**: Both apps sign the person out, then clean up their own data.
